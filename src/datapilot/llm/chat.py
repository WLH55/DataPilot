"""Unified OpenAI-compatible chat gateway with stdlib retry, sanitization, and role routing."""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, Self, runtime_checkable
from urllib.parse import quote, quote_plus

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI

from datapilot.core.contracts import ChatMessage, ChatToolCall
from datapilot.core.errors import ConfigurationError, DataPilotError

LlmRole = Literal["reasoning", "fast", "judge"]

DEFAULT_LLM_TIMEOUT_SEC = 120.0
DEFAULT_LLM_MAX_RETRIES = 3
DEFAULT_LLM_CONTEXT_WINDOW = 128_000
DEFAULT_RETRY_BASE_DELAY_SEC = 0.5
MAX_RETRY_DELAY_SEC = 10.0

LLM_BASE_URL_ENV = "DATAPILOT_LLM_BASE_URL"
LLM_API_KEY_ENV = "DATAPILOT_LLM_API_KEY"
LLM_MODEL_ENV = "DATAPILOT_LLM_MODEL"
LLM_TIMEOUT_ENV = "DATAPILOT_LLM_TIMEOUT_SEC"
LLM_MAX_RETRIES_ENV = "DATAPILOT_LLM_MAX_RETRIES"
LLM_CONTEXT_WINDOW_ENV = "DATAPILOT_LLM_CONTEXT_WINDOW"

LLM_FAST_PREFIX = "DATAPILOT_LLM_FAST_"
LLM_JUDGE_PREFIX = "DATAPILOT_LLM_JUDGE_"

__all__ = [
    "ChatClient",
    "ChatResponse",
    "ChatStreamChunk",
    "DEFAULT_LLM_CONTEXT_WINDOW",
    "DEFAULT_LLM_MAX_RETRIES",
    "DEFAULT_LLM_TIMEOUT_SEC",
    "LLM_API_KEY_ENV",
    "LLM_BASE_URL_ENV",
    "LLM_CONTEXT_WINDOW_ENV",
    "LLM_FAST_PREFIX",
    "LLM_JUDGE_PREFIX",
    "LLM_MAX_RETRIES_ENV",
    "LLM_MODEL_ENV",
    "LLM_TIMEOUT_ENV",
    "LlmConfig",
    "LlmError",
    "LlmRole",
    "LlmRoleConfig",
    "ModelRouter",
    "OpenAIChatClient",
    "TokenUsage",
    "ToolDefinition",
]


class LlmError(DataPilotError):
    """Raised when an upstream chat LLM request fails or returns malformed output."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


def _parse_int_env(raw: str, env_name: str) -> int:
    try:
        return int(raw)
    except ValueError:
        raise ConfigurationError(f"环境变量 {env_name} 必须为整数，当前值: {raw!r}") from None


def _parse_float_env(raw: str, env_name: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise ConfigurationError(f"环境变量 {env_name} 必须为数字，当前值: {raw!r}") from None
    if not math.isfinite(value):
        raise ConfigurationError(f"环境变量 {env_name} 必须为有限数字")
    return value


@dataclass(frozen=True, slots=True)
class LlmRoleConfig:
    """Validated endpoint configuration for one LLM role."""

    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout_sec: float = DEFAULT_LLM_TIMEOUT_SEC
    max_retries: int = DEFAULT_LLM_MAX_RETRIES
    context_window: int = DEFAULT_LLM_CONTEXT_WINDOW

    def __post_init__(self) -> None:
        base_url = self.base_url.strip()
        api_key = self.api_key.strip()
        model = self.model.strip()
        if not base_url or not base_url.startswith(("http://", "https://")):
            raise ConfigurationError(
                f"LLM base_url 必须为合法 http(s) URL，当前值: {self.base_url!r}"
            )
        if not api_key:
            raise ConfigurationError("LLM api_key 不能为空")
        if not model:
            raise ConfigurationError("LLM model 不能为空")
        if not math.isfinite(self.timeout_sec) or self.timeout_sec <= 0:
            raise ConfigurationError(f"LLM timeout_sec 必须大于 0，当前值: {self.timeout_sec}")
        if self.max_retries < 0:
            raise ConfigurationError(f"LLM max_retries 不能为负数，当前值: {self.max_retries}")
        if self.context_window < 1024:
            raise ConfigurationError(
                f"LLM context_window 不能小于 1024，当前值: {self.context_window}"
            )
        object.__setattr__(self, "base_url", base_url)
        object.__setattr__(self, "api_key", api_key)
        object.__setattr__(self, "model", model)


def _load_role_from_env(
    source: Mapping[str, str],
    *,
    prefix: str,
    role_label: str,
    required: bool,
    fallback_timeout: float = DEFAULT_LLM_TIMEOUT_SEC,
    fallback_retries: int = DEFAULT_LLM_MAX_RETRIES,
    fallback_window: int = DEFAULT_LLM_CONTEXT_WINDOW,
) -> LlmRoleConfig | None:
    base_env = f"{prefix}BASE_URL"
    key_env = f"{prefix}API_KEY"
    model_env = f"{prefix}MODEL"
    timeout_env = f"{prefix}TIMEOUT_SEC"
    retries_env = f"{prefix}MAX_RETRIES"
    window_env = f"{prefix}CONTEXT_WINDOW"

    base_url = source.get(base_env, "").strip()
    api_key = source.get(key_env, "").strip()
    model = source.get(model_env, "").strip()
    timeout_raw = source.get(timeout_env, "").strip()
    retries_raw = source.get(retries_env, "").strip()
    window_raw = source.get(window_env, "").strip()

    any_set = any((base_url, api_key, model, timeout_raw, retries_raw, window_raw))
    if not any_set:
        if required:
            raise ConfigurationError(
                f"未配置 {role_label} 对话大模型，请设置环境变量: "
                f"{base_env}, {key_env}, {model_env}"
            )
        return None

    missing = [
        name
        for name, value in ((base_env, base_url), (key_env, api_key), (model_env, model))
        if not value
    ]
    if missing:
        raise ConfigurationError(f"{role_label} 模型配置不完整，缺少环境变量: {', '.join(missing)}")

    timeout_sec = _parse_float_env(timeout_raw, timeout_env) if timeout_raw else fallback_timeout
    max_retries = _parse_int_env(retries_raw, retries_env) if retries_raw else fallback_retries
    context_window = _parse_int_env(window_raw, window_env) if window_raw else fallback_window
    return LlmRoleConfig(
        base_url=base_url,
        api_key=api_key,
        model=model,
        timeout_sec=timeout_sec,
        max_retries=max_retries,
        context_window=context_window,
    )


@dataclass(frozen=True, slots=True)
class LlmConfig:
    """Multi-role chat LLM configuration; optional sub-roles fall back to reasoning."""

    reasoning: LlmRoleConfig
    fast: LlmRoleConfig | None = None
    judge: LlmRoleConfig | None = None

    @classmethod
    def from_env(
        cls,
        *,
        required: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> LlmConfig | None:
        """Load main and optional sub-role LLM configurations from environment variables."""
        source = os.environ if env is None else env
        fast_cfg = _load_role_from_env(
            source,
            prefix=LLM_FAST_PREFIX,
            role_label="FAST",
            required=False,
        )
        judge_cfg = _load_role_from_env(
            source,
            prefix=LLM_JUDGE_PREFIX,
            role_label="JUDGE",
            required=False,
        )
        has_sub_role = fast_cfg is not None or judge_cfg is not None
        main_cfg = _load_role_from_env(
            source,
            prefix="DATAPILOT_LLM_",
            role_label="主模型 (reasoning)",
            required=required or has_sub_role,
        )
        if main_cfg is None:
            return None
        return cls(reasoning=main_cfg, fast=fast_cfg, judge=judge_cfg)


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """Provider-agnostic function tool schema handed to chat models."""

    name: str
    description: str
    parameters: Mapping[str, Any]

    def to_openai_tool(self) -> dict[str, Any]:
        """Serialize into OpenAI Chat Completions tool specification."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Normalized token usage counts reported by an LLM provider."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ChatResponse:
    """Normalized non-streaming chat completion response."""

    message: ChatMessage
    usage: TokenUsage
    model: str
    finish_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ChatStreamChunk:
    """Reserved incremental chunk shape for Spec C SSE streaming."""

    delta_content: str = ""
    delta_reasoning: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None


@runtime_checkable
class ChatClient(Protocol):
    """Minimal async chat model client protocol."""

    @property
    def model_name(self) -> str:
        """Configured model identifier."""

    @property
    def context_window(self) -> int:
        """Declared context window size in tokens."""

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        """Execute one chat completion request and return a normalized response."""

    def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[ChatStreamChunk]:
        """Reserved streaming completion interface (implemented in Spec C)."""

    async def aclose(self) -> None:
        """Release underlying HTTP resources."""


def _serialize_chat_message(msg: ChatMessage) -> dict[str, Any]:
    if msg.role == "tool":
        return {
            "role": "tool",
            "tool_call_id": msg.tool_call_id or "",
            "content": msg.content if msg.content is not None else "",
        }
    if msg.role == "assistant":
        payload: dict[str, Any] = {
            "role": "assistant",
            "content": msg.content if (msg.content is not None or msg.tool_calls) else "",
        }
        if msg.tool_calls:
            serialized_tcs: list[dict[str, Any]] = []
            for tc in msg.tool_calls:
                tc_item: dict[str, Any] = {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                if tc.extra_content is not None:
                    tc_item["extra_content"] = dict(tc.extra_content)
                serialized_tcs.append(tc_item)
            payload["tool_calls"] = serialized_tcs
        if msg.reasoning_content is not None:
            payload["reasoning_content"] = msg.reasoning_content
        if msg.extra_content is not None:
            payload["extra_content"] = dict(msg.extra_content)
        return payload
    return {
        "role": msg.role,
        "content": msg.content if msg.content is not None else "",
    }


def _extract_optional_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _extract_reasoning_content(raw_msg: Any) -> str | None:
    direct = getattr(raw_msg, "reasoning_content", None)
    if isinstance(direct, str) and direct:
        return direct
    extra = getattr(raw_msg, "model_extra", None)
    if isinstance(extra, Mapping):
        val = extra.get("reasoning_content")
        if isinstance(val, str) and val:
            return val
    return None


def _extract_extra_content(raw_obj: Any) -> dict[str, Any] | None:
    direct = getattr(raw_obj, "extra_content", None)
    if isinstance(direct, Mapping) and direct:
        return dict(direct)
    model_extra = getattr(raw_obj, "model_extra", None)
    if isinstance(model_extra, Mapping):
        nested = model_extra.get("extra_content")
        if isinstance(nested, Mapping) and nested:
            return dict(nested)
    if isinstance(raw_obj, Mapping):
        mapped = raw_obj.get("extra_content")
        if isinstance(mapped, Mapping) and mapped:
            return dict(mapped)
    return None


def _normalize_content(raw_content: Any) -> str | None:
    if raw_content is None:
        return None
    if isinstance(raw_content, str):
        return raw_content
    if isinstance(raw_content, Sequence) and not isinstance(raw_content, (bytes, bytearray)):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
            else:
                text = getattr(item, "text", None)
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(raw_content)


def _normalize_tool_calls(raw_tool_calls: Any, *, step_hint: int) -> tuple[ChatToolCall, ...]:
    if not raw_tool_calls or not isinstance(raw_tool_calls, Sequence):
        return ()
    normalized: list[ChatToolCall] = []
    for idx, raw_tc in enumerate(raw_tool_calls):
        raw_id = getattr(raw_tc, "id", None)
        if raw_id is None and isinstance(raw_tc, Mapping):
            raw_id = raw_tc.get("id")
        tc_id = str(raw_id).strip() if raw_id is not None else ""
        if not tc_id:
            tc_id = f"call_{step_hint}_{idx}"

        fn = getattr(raw_tc, "function", None)
        if fn is None and isinstance(raw_tc, Mapping):
            fn = raw_tc.get("function")
        raw_name = getattr(fn, "name", None) if fn is not None else None
        if raw_name is None and isinstance(fn, Mapping):
            raw_name = fn.get("name")
        name = str(raw_name or "").strip()

        raw_args = getattr(fn, "arguments", None) if fn is not None else None
        if raw_args is None and isinstance(fn, Mapping):
            raw_args = fn.get("arguments")
        if raw_args is None:
            arguments = "{}"
        elif isinstance(raw_args, Mapping):
            arguments = json.dumps(dict(raw_args), ensure_ascii=False)
        else:
            args_str = str(raw_args)
            arguments = args_str if args_str.strip() else "{}"

        normalized.append(
            ChatToolCall(
                id=tc_id,
                name=name,
                arguments=arguments,
                extra_content=_extract_extra_content(raw_tc),
            )
        )
    return tuple(normalized)


def _classify_exception(exc: Exception) -> tuple[int | None, bool]:
    """Return (http_status_code, retryable) for transient upstream failures."""
    if isinstance(exc, (APITimeoutError, APIConnectionError, TimeoutError, ConnectionError)):
        return None, True
    if isinstance(exc, APIStatusError):
        code = int(exc.status_code)
        return code, (code == 429 or code >= 500)
    raw_code = getattr(exc, "status_code", None)
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code, (raw_code == 429 or raw_code >= 500)
    return None, False


class OpenAIChatClient:
    """Thin AsyncOpenAI chat wrapper with stdlib backoff retry and API key redaction."""

    def __init__(
        self,
        config: LlmRoleConfig,
        *,
        client: Any | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        retry_base_delay_sec: float = DEFAULT_RETRY_BASE_DELAY_SEC,
    ) -> None:
        self.__config = config
        self.__owns_client = client is None
        self.__sleep_fn = sleep_fn
        self.__retry_base_delay_sec = retry_base_delay_sec
        self.__client: Any = (
            client
            if client is not None
            else AsyncOpenAI(
                api_key=config.api_key,
                base_url=config.base_url,
                timeout=config.timeout_sec,
                max_retries=0,
            )
        )

    @property
    def model_name(self) -> str:
        """Configured chat model identifier."""
        return self.__config.model

    @property
    def context_window(self) -> int:
        """Configured model context window size in tokens."""
        return self.__config.context_window

    def __sanitize_error(self, message: str) -> str:
        sanitized = message
        api_key = self.__config.api_key
        if api_key:
            sanitized = sanitized.replace(api_key, "***")
            for encoded_key in (quote(api_key, safe=""), quote_plus(api_key)):
                if encoded_key and encoded_key != api_key:
                    sanitized = sanitized.replace(encoded_key, "***")
        return sanitized

    def __compute_backoff(self, attempt: int) -> float:
        base = min(self.__retry_base_delay_sec * (2**attempt), MAX_RETRY_DELAY_SEC)
        jitter = random.uniform(0.0, 0.25 * base)
        return float(min(base + jitter, MAX_RETRY_DELAY_SEC))

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        """Call chat.completions.create with finite backoff retry and vendor normalization."""
        kwargs: dict[str, Any] = {
            "model": self.__config.model,
            "messages": [_serialize_chat_message(m) for m in messages],
        }
        if tools:
            kwargs["tools"] = [tool.to_openai_tool() for tool in tools]
            kwargs["tool_choice"] = "auto"
        if temperature is not None:
            kwargs["temperature"] = temperature
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens

        response: Any = None
        max_attempts = self.__config.max_retries + 1
        for attempt in range(max_attempts):
            try:
                response = await self.__client.chat.completions.create(**kwargs)
                break
            except Exception as exc:
                status_code, retryable = _classify_exception(exc)
                if retryable and attempt + 1 < max_attempts:
                    await self.__sleep_fn(self.__compute_backoff(attempt))
                    continue
                detail = self.__sanitize_error(str(exc))
                raise LlmError(
                    f"对话模型调用失败 (model={self.__config.model}): {detail}",
                    status_code=status_code,
                    retryable=retryable,
                ) from None

        choices = getattr(response, "choices", None)
        if not isinstance(choices, Sequence) or not choices:
            raise LlmError(f"对话模型返回缺少 choices (model={self.__config.model})")

        first_choice = choices[0]
        raw_msg = getattr(first_choice, "message", None)
        if raw_msg is None:
            raise LlmError(f"对话模型返回缺少 message (model={self.__config.model})")

        content = _normalize_content(getattr(raw_msg, "content", None))
        reasoning_content = _extract_reasoning_content(raw_msg)
        msg_extra_content = _extract_extra_content(raw_msg)
        tool_calls = _normalize_tool_calls(
            getattr(raw_msg, "tool_calls", None),
            step_hint=step_hint,
        )
        raw_usage = getattr(response, "usage", None)
        if isinstance(raw_usage, Mapping):
            usage = TokenUsage(
                prompt_tokens=_extract_optional_int(raw_usage.get("prompt_tokens")),
                completion_tokens=_extract_optional_int(raw_usage.get("completion_tokens")),
                total_tokens=_extract_optional_int(raw_usage.get("total_tokens")),
            )
        else:
            usage = TokenUsage(
                prompt_tokens=_extract_optional_int(getattr(raw_usage, "prompt_tokens", None)),
                completion_tokens=_extract_optional_int(
                    getattr(raw_usage, "completion_tokens", None)
                ),
                total_tokens=_extract_optional_int(getattr(raw_usage, "total_tokens", None)),
            )
        finish_reason = getattr(first_choice, "finish_reason", None)
        resp_model = getattr(response, "model", None) or self.__config.model
        return ChatResponse(
            message=ChatMessage(
                role="assistant",
                content=content,
                tool_calls=tool_calls,
                reasoning_content=reasoning_content,
                extra_content=msg_extra_content,
            ),
            usage=usage,
            model=str(resp_model),
            finish_reason=str(finish_reason) if finish_reason is not None else None,
        )

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[ChatStreamChunk]:
        """Reserved streaming completion hook (implemented in Spec C)."""
        del messages, tools, temperature, max_tokens
        raise NotImplementedError("OpenAIChatClient.stream() 将在 Spec C 实现")
        if False:  # pragma: no cover - keeps method typed as AsyncIterator
            yield ChatStreamChunk()

    async def aclose(self) -> None:
        """Close the internally owned AsyncOpenAI client."""
        if self.__owns_client:
            await self.__client.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()


class ModelRouter:
    """Role-based router falling back unconfigured FAST/JUDGE roles to the main model."""

    def __init__(
        self,
        *,
        reasoning: ChatClient,
        fast: ChatClient | None = None,
        judge: ChatClient | None = None,
    ) -> None:
        self._reasoning = reasoning
        self._fast = fast
        self._judge = judge

    @classmethod
    def from_config(cls, config: LlmConfig) -> ModelRouter:
        """Construct a ModelRouter with OpenAIChatClient instances from LlmConfig."""
        return cls(
            reasoning=OpenAIChatClient(config.reasoning),
            fast=OpenAIChatClient(config.fast) if config.fast is not None else None,
            judge=OpenAIChatClient(config.judge) if config.judge is not None else None,
        )

    @classmethod
    def from_env(
        cls,
        *,
        required: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> ModelRouter | None:
        """Load LlmConfig from env and build a ModelRouter, or None if unconfigured."""
        cfg = LlmConfig.from_env(required=required, env=env)
        if cfg is None:
            return None
        return cls.from_config(cfg)

    def client_for(self, role: LlmRole) -> ChatClient:
        """Resolve the active ChatClient for role, falling back to reasoning when unset."""
        if role == "fast" and self._fast is not None:
            return self._fast
        if role == "judge" and self._judge is not None:
            return self._judge
        return self._reasoning

    async def complete(
        self,
        role: LlmRole,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        """Route a non-streaming completion call to the client assigned to role."""
        return await self.client_for(role).complete(
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
            step_hint=step_hint,
        )

    def stream(
        self,
        role: LlmRole,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[ChatStreamChunk]:
        """Route a streaming completion call to the client assigned to role."""
        return self.client_for(role).stream(
            messages,
            tools=tools,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def aclose(self) -> None:
        """Close all distinct underlying ChatClient instances."""
        seen: set[int] = set()
        for client in (self._reasoning, self._fast, self._judge):
            if client is not None and id(client) not in seen:
                seen.add(id(client))
                await client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()
