"""Resilient async four-role OpenAI-compatible LLM router with tenacity retries."""

from __future__ import annotations

import inspect
import re
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

import openai
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.llm.config import REDACTED_SECRET, LlmSettings, ModelRole, RoleEndpointConfig
from datapilot.llm.tokens import TokenCounter

_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")


class LlmMessage(BaseModel):
    """Normalized chat message passed to OpenAI-compatible chat endpoints."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str
    name: str | None = None
    tool_call_id: str | None = None

    def to_openai_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": self.role, "content": self.content}
        if self.name is not None:
            payload["name"] = self.name
        if self.tool_call_id is not None:
            payload["tool_call_id"] = self.tool_call_id
        return payload


class ToolCallRequest(BaseModel):
    """Structured tool invocation emitted by an assistant completion."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments_json: str


class ChatCompletionResult(BaseModel):
    """Structured result returned by LlmRouter.chat()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: ModelRole
    model: str
    content: str
    tool_calls: tuple[ToolCallRequest, ...] = ()
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(ge=0.0)
    finish_reason: str | None = None


class EmbeddingResult(BaseModel):
    """Structured vector batch returned by LlmRouter.embed()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str
    vectors: tuple[tuple[float, ...], ...]
    dimensions: int = Field(ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(ge=0.0)


def _default_client_factory(endpoint: RoleEndpointConfig) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=endpoint.api_key.get_secret_value(),
        base_url=endpoint.base_url,
        timeout=endpoint.timeout_sec,
        max_retries=0,
    )


def _redact_secrets(text: str, endpoint: RoleEndpointConfig) -> str:
    cleaned = text.replace(endpoint.api_key.get_secret_value(), REDACTED_SECRET)
    cleaned = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED_SECRET}", cleaned)
    return _SK_TOKEN_RE.sub(REDACTED_SECRET, cleaned)


def _translate_upstream_error(exc: Exception, endpoint: RoleEndpointConfig) -> DataPilotError:
    base_details: dict[str, Any] = {"role": endpoint.role.value, "model": endpoint.model}
    if isinstance(exc, RetryableTransientError):
        return RetryableTransientError(
            exc.code, _redact_secrets(exc.message, endpoint), details=exc.details
        )
    safe_msg = _redact_secrets(str(exc), endpoint)
    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        details = {**base_details, "status_code": status}
        if status in (401, 403):
            return FailClosedError(
                "LLM_AUTH_ERROR",
                f"LLM authentication failed for role '{endpoint.role.value}': {safe_msg}",
                details=details,
            )
        if status in (400, 422):
            return RecoverableToolError(
                "LLM_BAD_REQUEST",
                f"LLM rejected request for role '{endpoint.role.value}': {safe_msg}",
                details=details,
            )
        if isinstance(exc, openai.InternalServerError) or status == 429 or status >= 500:
            return RetryableTransientError(
                "LLM_TRANSIENT_ERROR",
                f"Transient LLM failure for role '{endpoint.role.value}': {safe_msg}",
                details=details,
            )
        return RecoverableToolError(
            "LLM_API_ERROR",
            f"LLM API error for role '{endpoint.role.value}': {safe_msg}",
            details=details,
        )
    if isinstance(
        exc, (openai.APITimeoutError, openai.APIConnectionError, TimeoutError, ConnectionError)
    ):
        return RetryableTransientError(
            "LLM_TRANSIENT_ERROR",
            f"Transient LLM failure for role '{endpoint.role.value}': {safe_msg}",
            details=base_details,
        )
    return RecoverableToolError(
        "LLM_API_ERROR",
        f"LLM client error for role '{endpoint.role.value}': {safe_msg}",
        details=base_details,
    )


class LlmRouter:
    """Four-role OpenAI-compatible async model router with controlled retries."""

    def __init__(
        self,
        settings: LlmSettings,
        client_factory: Callable[[RoleEndpointConfig], Any] | None = None,
        token_counter: TokenCounter | None = None,
        *,
        retry_base_delay_sec: float = 0.25,
    ) -> None:
        if retry_base_delay_sec < 0.0:
            raise ValueError("retry_base_delay_sec must be non-negative.")
        self.__settings = settings
        self.__client_factory: Callable[[RoleEndpointConfig], Any] = (
            client_factory if client_factory is not None else _default_client_factory
        )
        self.__token_counter = token_counter if token_counter is not None else TokenCounter()
        self.__retry_base_delay_sec = retry_base_delay_sec
        self.__clients: dict[ModelRole, Any] = {}

    @property
    def is_embed_configured(self) -> bool:
        """Whether the opt-in embedding role is configured and ready for calls."""
        return self.__settings.is_embed_configured

    def __get_client(self, endpoint: RoleEndpointConfig) -> Any:
        client = self.__clients.get(endpoint.role)
        if client is None:
            client = self.__client_factory(endpoint)
            self.__clients[endpoint.role] = client
        return client

    async def __call_chat(
        self,
        endpoint: RoleEndpointConfig,
        normalized_messages: list[dict[str, Any]],
        request_kwargs: dict[str, Any],
    ) -> ChatCompletionResult:
        client = self.__get_client(endpoint)
        start = time.perf_counter()
        try:
            response = await client.chat.completions.create(**request_kwargs)
        except (openai.OpenAIError, TimeoutError, ConnectionError, RetryableTransientError) as exc:
            raise _translate_upstream_error(exc, endpoint) from None
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        choices = getattr(response, "choices", None)
        if not choices:
            raise RecoverableToolError(
                "LLM_EMPTY_RESPONSE",
                f"LLM role '{endpoint.role.value}' returned no completion choices.",
                details={"role": endpoint.role.value, "model": endpoint.model},
            )
        choice = choices[0]
        message = choice.message
        content = message.content if isinstance(message.content, str) else ""
        raw_tool_calls = getattr(message, "tool_calls", None) or ()
        tool_calls = tuple(
            ToolCallRequest(
                id=str(tc.id),
                name=str(tc.function.name),
                arguments_json=str(tc.function.arguments or ""),
            )
            for tc in raw_tool_calls
            if getattr(tc, "function", None) is not None
        )
        response_model = str(getattr(response, "model", None) or endpoint.model)
        usage = getattr(response, "usage", None)
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            total_tokens = int(
                getattr(usage, "total_tokens", 0) or (prompt_tokens + completion_tokens)
            )
        else:
            prompt_tokens = self.__token_counter.count_messages(
                normalized_messages, model=response_model
            )
            completion_tokens = self.__token_counter.count_text(content, model=response_model)
            total_tokens = prompt_tokens + completion_tokens
        finish_reason = getattr(choice, "finish_reason", None)
        return ChatCompletionResult(
            role=endpoint.role,
            model=response_model,
            content=content,
            tool_calls=tool_calls,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            finish_reason=str(finish_reason) if finish_reason is not None else None,
        )

    async def __call_embed(
        self,
        endpoint: RoleEndpointConfig,
        inputs: list[str],
    ) -> EmbeddingResult:
        client = self.__get_client(endpoint)
        start = time.perf_counter()
        try:
            response = await client.embeddings.create(model=endpoint.model, input=inputs)
        except (openai.OpenAIError, TimeoutError, ConnectionError, RetryableTransientError) as exc:
            raise _translate_upstream_error(exc, endpoint) from None
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        data = getattr(response, "data", None)
        if not data or len(data) != len(inputs):
            raise RecoverableToolError(
                "LLM_INVALID_RESPONSE",
                (
                    f"Embedding endpoint returned {len(data) if data else 0} vectors "
                    f"for {len(inputs)} inputs."
                ),
                details={"model": endpoint.model},
            )
        ordered = [
            item
            for _, item in sorted(
                enumerate(data),
                key=lambda pair: getattr(pair[1], "index", pair[0]),
            )
        ]
        vectors = tuple(tuple(float(v) for v in item.embedding) for item in ordered)
        dims = len(vectors[0])
        if dims == 0 or any(len(vec) != dims for vec in vectors):
            raise RecoverableToolError(
                "LLM_INVALID_RESPONSE",
                "Embedding endpoint returned empty or mismatched vector dimensions.",
                details={"model": endpoint.model},
            )
        response_model = str(getattr(response, "model", None) or endpoint.model)
        usage = getattr(response, "usage", None)
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        else:
            prompt_tokens = sum(
                self.__token_counter.count_text(text, model=response_model) for text in inputs
            )
        return EmbeddingResult(
            model=response_model,
            vectors=vectors,
            dimensions=dims,
            prompt_tokens=prompt_tokens,
            latency_ms=latency_ms,
        )

    def __retrying(self, endpoint: RoleEndpointConfig) -> AsyncRetrying:
        return AsyncRetrying(
            stop=stop_after_attempt(endpoint.max_retries + 1),
            wait=wait_exponential(
                multiplier=self.__retry_base_delay_sec,
                min=self.__retry_base_delay_sec,
                max=max(self.__retry_base_delay_sec, 4.0),
            ),
            retry=retry_if_exception_type(RetryableTransientError),
            reraise=True,
        )

    async def chat(
        self,
        role: ModelRole,
        messages: Sequence[LlmMessage | Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ChatCompletionResult:
        """Execute a chat completion for the given logical role with transient retries."""
        if role is ModelRole.EMBED:
            raise FailClosedError(
                "LLM_INVALID_ROLE_OPERATION",
                "ModelRole.EMBED cannot be used for chat completions; call embed() instead.",
            )
        if not messages:
            raise RecoverableToolError(
                "LLM_BAD_REQUEST",
                "Chat completion requires at least one message.",
            )
        endpoint = self.__settings.resolve_role(role)
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        request_kwargs: dict[str, Any] = {
            "model": endpoint.model,
            "messages": normalized,
            "temperature": temperature,
        }
        if tools is not None:
            request_kwargs["tools"] = [dict(tool) for tool in tools]
        if response_format is not None:
            request_kwargs["response_format"] = dict(response_format)
        if max_tokens is not None:
            request_kwargs["max_tokens"] = max_tokens
        async for attempt in self.__retrying(endpoint):
            with attempt:
                return await self.__call_chat(endpoint, normalized, request_kwargs)
        raise RuntimeError("tenacity retrying loop exited unexpectedly.")  # pragma: no cover

    async def embed(self, texts: Sequence[str]) -> EmbeddingResult:
        """Generate embeddings via the explicit opt-in EMBED role."""
        if not self.is_embed_configured:
            raise FailClosedError(
                "EMBED_NOT_CONFIGURED",
                "Embedding role is not configured; set DATAPILOT_LLM_EMBED_MODEL to enable it.",
            )
        endpoint = self.__settings.resolve_role(ModelRole.EMBED)
        inputs = list(texts)
        if not inputs:
            return EmbeddingResult(
                model=endpoint.model,
                vectors=(),
                dimensions=0,
                prompt_tokens=0,
                latency_ms=0.0,
            )
        async for attempt in self.__retrying(endpoint):
            with attempt:
                return await self.__call_embed(endpoint, inputs)
        raise RuntimeError("tenacity retrying loop exited unexpectedly.")  # pragma: no cover

    async def embed_if_configured(self, texts: Sequence[str]) -> list[list[float]] | None:
        """Return embedding vectors if EMBED is configured, else None with zero HTTP calls."""
        if not self.is_embed_configured:
            return None
        result = await self.embed(texts)
        return [list(vector) for vector in result.vectors]

    async def aclose(self) -> None:
        """Close all cached underlying SDK clients."""
        clients = list(self.__clients.values())
        self.__clients.clear()
        for client in clients:
            close_fn = getattr(client, "close", None) or getattr(client, "aclose", None)
            if callable(close_fn):
                maybe_awaitable = close_fn()
                if inspect.isawaitable(maybe_awaitable):
                    await maybe_awaitable

    def __repr__(self) -> str:
        roles: list[str] = []
        for role in ModelRole:
            try:
                self.__settings.resolve_role(role)
            except FailClosedError:
                continue
            roles.append(role.value)
        return f"LlmRouter(configured_roles={roles!r}, embed_configured={self.is_embed_configured})"

    __str__ = __repr__
