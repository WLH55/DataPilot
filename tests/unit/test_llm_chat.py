"""Offline unit tests for the OpenAI-compatible chat gateway and ModelRouter."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, quote_plus

import httpx2
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

from datapilot.core.contracts import ChatMessage
from datapilot.core.errors import ConfigurationError
from datapilot.llm.chat import (
    ChatResponse,
    LlmConfig,
    LlmError,
    LlmRoleConfig,
    ModelRouter,
    OpenAIChatClient,
    ToolDefinition,
)


class _FakeStatusError(Exception):
    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class _StubCompletionsAPI:
    def __init__(self, outcomes: Sequence[Any]) -> None:
        self._outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Any:
        self.requests.append(dict(kwargs))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _StubAsyncOpenAI:
    def __init__(self, outcomes: Sequence[Any]) -> None:
        self.api = _StubCompletionsAPI(outcomes)
        self.chat = SimpleNamespace(completions=self.api)
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _ok_raw_response(
    *,
    content: str | None = "ok",
    tool_calls: list[Any] | None = None,
    reasoning_content: str | None = None,
    prompt_tokens: int | None = 120,
    completion_tokens: int | None = 35,
    total_tokens: int | None = 155,
    model: str = "main-model",
) -> Any:
    msg = SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=reasoning_content,
    )
    usage = SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason="stop")],
        usage=usage,
        model=model,
    )


def test_llm_config_fallback_and_partial_env_fail_fast() -> None:
    # Unconfigured optional returns None
    assert LlmConfig.from_env(required=False, env={}) is None
    with pytest.raises(ConfigurationError, match="DATAPILOT_LLM_BASE_URL"):
        LlmConfig.from_env(required=True, env={})

    # Main only -> fast & judge are None (router falls back)
    env_main = {
        "DATAPILOT_LLM_BASE_URL": "https://api.example.com/v1",
        "DATAPILOT_LLM_API_KEY": "test-key-main",
        "DATAPILOT_LLM_MODEL": "main-llm",
    }
    cfg = LlmConfig.from_env(required=True, env=env_main)
    assert cfg is not None
    assert cfg.reasoning.model == "main-llm"
    assert cfg.fast is None
    assert cfg.judge is None

    # Partial main config fails fast naming missing env vars
    with pytest.raises(ConfigurationError, match="DATAPILOT_LLM_API_KEY"):
        LlmConfig.from_env(
            required=False,
            env={"DATAPILOT_LLM_BASE_URL": "https://api.example.com/v1"},
        )

    # Partial FAST sub-role fails fast naming missing env vars
    with pytest.raises(ConfigurationError, match="DATAPILOT_LLM_FAST_MODEL"):
        LlmConfig.from_env(
            required=False,
            env={
                **env_main,
                "DATAPILOT_LLM_FAST_BASE_URL": "https://fast.example.com/v1",
                "DATAPILOT_LLM_FAST_API_KEY": "fast-key",
            },
        )

    # Sub-role set without main config fails fast
    with pytest.raises(ConfigurationError, match="DATAPILOT_LLM_BASE_URL"):
        LlmConfig.from_env(
            required=False,
            env={
                "DATAPILOT_LLM_JUDGE_BASE_URL": "https://judge.example.com/v1",
                "DATAPILOT_LLM_JUDGE_API_KEY": "judge-key",
                "DATAPILOT_LLM_JUDGE_MODEL": "judge-llm",
            },
        )


async def test_model_router_role_fallback_and_override() -> None:
    main_stub = _StubAsyncOpenAI([_ok_raw_response(content="from-main", model="main-llm")] * 3)
    fast_stub = _StubAsyncOpenAI([_ok_raw_response(content="from-fast", model="fast-llm")])

    main_client = OpenAIChatClient(
        LlmRoleConfig(base_url="https://api.example.com/v1", api_key="k1", model="main-llm"),
        client=main_stub,
    )
    router_fallback = ModelRouter(reasoning=main_client)
    assert router_fallback.client_for("reasoning") is main_client
    assert router_fallback.client_for("fast") is main_client
    assert router_fallback.client_for("judge") is main_client

    r1 = await router_fallback.complete("fast", [ChatMessage(role="user", content="hi")])
    r2 = await router_fallback.complete("judge", [ChatMessage(role="user", content="hi")])
    assert r1.message.content == "from-main"
    assert r2.message.content == "from-main"

    fast_client = OpenAIChatClient(
        LlmRoleConfig(base_url="https://fast.example.com/v1", api_key="k2", model="fast-llm"),
        client=fast_stub,
    )
    router_override = ModelRouter(reasoning=main_client, fast=fast_client)
    r3 = await router_override.complete("fast", [ChatMessage(role="user", content="hi")])
    assert r3.message.content == "from-fast"
    assert router_override.client_for("judge") is main_client


async def test_retry_on_429_and_503_then_succeed_with_usage() -> None:
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    stub = _StubAsyncOpenAI(
        [
            _FakeStatusError("rate limited", status_code=429),
            _FakeStatusError("service unavailable", status_code=503),
            _ok_raw_response(
                content="recovered",
                prompt_tokens=321,
                completion_tokens=45,
                total_tokens=366,
            ),
        ]
    )
    client = OpenAIChatClient(
        LlmRoleConfig(
            base_url="https://api.example.com/v1",
            api_key="my-secret",
            model="main-llm",
            max_retries=3,
        ),
        client=stub,
        sleep_fn=_fake_sleep,
        retry_base_delay_sec=0.1,
    )
    res: ChatResponse = await client.complete([ChatMessage(role="user", content="hello")])
    assert res.message.content == "recovered"
    assert res.usage.prompt_tokens == 321
    assert res.usage.completion_tokens == 45
    assert res.usage.total_tokens == 366
    assert len(sleeps) == 2
    assert len(stub.api.requests) == 3


async def test_api_key_redacted_in_plaintext_and_url_encoded_errors() -> None:
    raw_secret = "tok+slash/eq=987654321"
    encoded_secret = quote(raw_secret, safe="")
    stub = _StubAsyncOpenAI(
        [
            _FakeStatusError(
                f"upstream failed with key={raw_secret} url_key={encoded_secret}",
                status_code=400,
            )
        ]
    )
    client = OpenAIChatClient(
        LlmRoleConfig(
            base_url="https://api.example.com/v1",
            api_key=raw_secret,
            model="main-llm",
            max_retries=2,
        ),
        client=stub,
    )
    with pytest.raises(LlmError) as exc_info:
        await client.complete([ChatMessage(role="user", content="test")])
    err_text = str(exc_info.value)
    assert raw_secret not in err_text
    assert encoded_secret not in err_text
    assert "***" in err_text
    assert exc_info.value.status_code == 400
    assert exc_info.value.retryable is False
    # Non-retryable 400 must not be retried
    assert len(stub.api.requests) == 1


async def test_vendor_normalization_missing_tool_id_empty_args_and_reasoning() -> None:
    tc_missing_id = SimpleNamespace(
        id=None,
        function=SimpleNamespace(name="retrieve_context", arguments=""),
    )
    tc_blank_id = SimpleNamespace(
        id="  ",
        function=SimpleNamespace(name="expand_table", arguments=None),
    )
    stub = _StubAsyncOpenAI(
        [
            _ok_raw_response(
                content=None,
                tool_calls=[tc_missing_id, tc_blank_id],
                reasoning_content="step-by-step thought",
                prompt_tokens=200,
                completion_tokens=60,
            )
        ]
    )
    client = OpenAIChatClient(
        LlmRoleConfig(base_url="https://api.example.com/v1", api_key="k", model="main-llm"),
        client=stub,
    )
    tool_def = ToolDefinition(
        name="retrieve_context",
        description="Search semantic layer",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
    )
    res = await client.complete(
        [ChatMessage(role="user", content="check roi")],
        tools=[tool_def],
        step_hint=4,
    )
    assert res.message.reasoning_content == "step-by-step thought"
    assert len(res.message.tool_calls) == 2
    assert res.message.tool_calls[0].id == "call_4_0"
    assert res.message.tool_calls[0].name == "retrieve_context"
    assert res.message.tool_calls[0].arguments == "{}"
    assert res.message.tool_calls[1].id == "call_4_1"
    assert res.message.tool_calls[1].arguments == "{}"

    # Dead stream() stubs are cleanly removed from ChatClient and ModelRouter
    assert not hasattr(client, "stream")
    assert not hasattr(ModelRouter, "stream")


async def test_real_openai_error_classes_quote_plus_redaction_and_dict_usage() -> None:
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    req = httpx2.Request("POST", "https://api.example.com/v1/chat/completions")
    resp_429 = httpx2.Response(429, request=req)
    resp_400 = httpx2.Response(400, request=req)
    raw_secret = "tok space+slash/eq=123"
    plus_secret = quote_plus(raw_secret)

    # 1. Real APITimeoutError + APIConnectionError + APIStatusError(429) all retry and recover;
    #    dict-shaped usage payload is parsed properly; assistant content=None without tools -> "".
    dict_usage_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="ok-real-errors", tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage={"prompt_tokens": 88, "completion_tokens": 12, "total_tokens": 100},
        model="main-llm",
    )
    stub = _StubAsyncOpenAI(
        [
            APITimeoutError(request=req),
            APIConnectionError(request=req),
            APIStatusError("rate limited", response=resp_429, body=None),
            dict_usage_resp,
        ]
    )
    client = OpenAIChatClient(
        LlmRoleConfig(
            base_url="https://api.example.com/v1",
            api_key=raw_secret,
            model="main-llm",
            max_retries=3,
        ),
        client=stub,
        sleep_fn=_fake_sleep,
        retry_base_delay_sec=0.01,
    )
    res = await client.complete(
        [
            ChatMessage(role="user", content="hi"),
            ChatMessage(role="assistant", content=None),
        ]
    )
    assert res.message.content == "ok-real-errors"
    assert res.usage.prompt_tokens == 88
    assert res.usage.completion_tokens == 12
    assert res.usage.total_tokens == 100
    assert len(sleeps) == 3
    assert stub.api.requests[0]["messages"][1]["content"] == ""

    # 2. Real non-retryable APIStatusError(400) redacts quote_plus form too
    stub_err = _StubAsyncOpenAI(
        [APIStatusError(f"bad key {plus_secret}", response=resp_400, body=None)]
    )
    client_err = OpenAIChatClient(
        LlmRoleConfig(
            base_url="https://api.example.com/v1",
            api_key=raw_secret,
            model="main-llm",
            max_retries=2,
        ),
        client=stub_err,
    )
    with pytest.raises(LlmError) as exc_info:
        await client_err.complete([ChatMessage(role="user", content="hi")])
    assert plus_secret not in str(exc_info.value)
    assert raw_secret not in str(exc_info.value)
    assert exc_info.value.status_code == 400
    assert exc_info.value.retryable is False
    assert len(stub_err.api.requests) == 1


async def test_extra_content_thought_signature_roundtrip() -> None:
    """Gemini 3/4 extra_content (thought_signature) on tool_calls & message survives round-trip."""
    tc_with_sig = SimpleNamespace(
        id="call_gem_1",
        function=SimpleNamespace(name="retrieve_context", arguments='{"query":"D6 ROI"}'),
        model_extra={"extra_content": {"google": {"thought_signature": "sig-abc-123"}}},
    )
    msg1 = SimpleNamespace(
        content=None,
        tool_calls=[tc_with_sig],
        reasoning_content=None,
        model_extra={"extra_content": {"google": {"msg_sig": "m-xyz"}}},
    )
    raw1 = SimpleNamespace(
        choices=[SimpleNamespace(message=msg1, finish_reason="tool_calls")],
        usage=SimpleNamespace(prompt_tokens=50, completion_tokens=15, total_tokens=65),
        model="gemini-4-hydrogen",
    )
    raw2 = _ok_raw_response(content="最终回答", model="gemini-4-hydrogen")
    stub = _StubAsyncOpenAI([raw1, raw2])
    client = OpenAIChatClient(
        LlmRoleConfig(
            base_url="https://api.example.com/v1",
            api_key="test-key",
            model="gemini-4-hydrogen",
        ),
        client=stub,
    )

    r1 = await client.complete([ChatMessage(role="user", content="查 D6 ROI")])
    assert r1.message.extra_content == {"google": {"msg_sig": "m-xyz"}}
    assert len(r1.message.tool_calls) == 1
    assert r1.message.tool_calls[0].extra_content == {
        "google": {"thought_signature": "sig-abc-123"}
    }

    r2 = await client.complete(
        [
            ChatMessage(role="user", content="查 D6 ROI"),
            r1.message,
            ChatMessage(
                role="tool",
                tool_call_id="call_gem_1",
                name="retrieve_context",
                content='{"status":"ok"}',
            ),
        ]
    )
    assert r2.message.content == "最终回答"
    sent_asst = stub.api.requests[1]["messages"][1]
    assert sent_asst["extra_content"] == {"google": {"msg_sig": "m-xyz"}}
    assert sent_asst["tool_calls"][0]["extra_content"] == {
        "google": {"thought_signature": "sig-abc-123"}
    }


async def test_tool_choice_forwarding_default_required_and_named_function() -> None:
    tool_def = ToolDefinition(
        name="submit_judge_verdict",
        description="Submit structured judge verdict",
        parameters={"type": "object", "properties": {"verdict": {"type": "string"}}},
    )
    stub = _StubAsyncOpenAI([_ok_raw_response(content="ok")] * 3)
    client = OpenAIChatClient(
        LlmRoleConfig(base_url="https://api.example.com/v1", api_key="k", model="judge-llm"),
        client=stub,
    )
    router = ModelRouter(reasoning=client, judge=client)

    await router.complete("judge", [ChatMessage(role="user", content="1")], tools=[tool_def])
    await router.complete(
        "judge",
        [ChatMessage(role="user", content="2")],
        tools=[tool_def],
        tool_choice="required",
    )
    forced_obj = {"type": "function", "function": {"name": "submit_judge_verdict"}}
    await router.complete(
        "judge",
        [ChatMessage(role="user", content="3")],
        tools=[tool_def],
        tool_choice=forced_obj,
    )

    assert stub.api.requests[0]["tool_choice"] == "auto"
    assert stub.api.requests[1]["tool_choice"] == "required"
    assert stub.api.requests[2]["tool_choice"] == forced_obj
