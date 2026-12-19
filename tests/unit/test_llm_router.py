"""Offline L1 unit tests for four-role LLM config, router retries, redaction, and tiktoken."""

from __future__ import annotations

import traceback
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest
from pydantic import SecretStr, ValidationError

from datapilot.core.errors import (
    FailClosedError,
    FailureDisposition,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.llm import (
    LlmMessage,
    LlmRouter,
    LlmSettings,
    ModelRole,
    RoleEndpointConfig,
    TokenCounter,
    check_context_budget,
)

_LLM_ENV_KEYS = (
    "DATAPILOT_LLM_BASE_URL",
    "DATAPILOT_LLM_API_KEY",
    "DATAPILOT_LLM_MODEL",
    "DATAPILOT_LLM_TIMEOUT_SEC",
    "DATAPILOT_LLM_MAX_RETRIES",
    "DATAPILOT_LLM_REASONING_BASE_URL",
    "DATAPILOT_LLM_REASONING_API_KEY",
    "DATAPILOT_LLM_REASONING_MODEL",
    "DATAPILOT_LLM_FAST_BASE_URL",
    "DATAPILOT_LLM_FAST_API_KEY",
    "DATAPILOT_LLM_FAST_MODEL",
    "DATAPILOT_LLM_EMBED_BASE_URL",
    "DATAPILOT_LLM_EMBED_API_KEY",
    "DATAPILOT_LLM_EMBED_MODEL",
    "DATAPILOT_LLM_JUDGE_BASE_URL",
    "DATAPILOT_LLM_JUDGE_API_KEY",
    "DATAPILOT_LLM_JUDGE_MODEL",
)


@pytest.fixture(autouse=True)
def _clean_llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _LLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _dummy_key(tag: str) -> str:
    return f"dummy-{tag}-key"


def _synthetic_sk_token(tag: str) -> str:
    return "-".join(("sk", "dummy", tag, "00000000"))


def _http_request(path: str = "/v1/chat/completions") -> httpx2.Request:
    return httpx2.Request("POST", f"https://api.example.test{path}")


def _http_response(status_code: int, path: str = "/v1/chat/completions") -> httpx2.Response:
    return httpx2.Response(status_code, request=_http_request(path))


def _chat_response(
    *,
    content: str = "ok",
    model: str = "gpt-4o-mini",
    tool_calls: list[Any] | None = None,
    usage: Any = "default",
    finish_reason: str = "stop",
) -> Any:
    usage_obj = (
        SimpleNamespace(prompt_tokens=15, completion_tokens=7, total_tokens=22)
        if usage == "default"
        else usage
    )
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    choice = SimpleNamespace(message=msg, finish_reason=finish_reason)
    return SimpleNamespace(model=model, choices=[choice], usage=usage_obj)


def _embed_response(
    vectors: list[tuple[int, list[float]]],
    *,
    model: str = "text-embedding-3-small",
    prompt_tokens: int | None = 12,
) -> Any:
    data = [SimpleNamespace(index=idx, embedding=vec) for idx, vec in vectors]
    usage = SimpleNamespace(prompt_tokens=prompt_tokens) if prompt_tokens is not None else None
    return SimpleNamespace(model=model, data=data, usage=usage)


class _FakeAsyncClient:
    def __init__(
        self,
        *,
        chat_handler: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
        embed_handler: Callable[[dict[str, Any]], Awaitable[Any]] | None = None,
    ) -> None:
        self.chat_calls: list[dict[str, Any]] = []
        self.embed_calls: list[dict[str, Any]] = []
        self.closed = False

        async def _create_chat(**kwargs: Any) -> Any:
            self.chat_calls.append(kwargs)
            assert chat_handler is not None
            return await chat_handler(kwargs)

        async def _create_embed(**kwargs: Any) -> Any:
            self.embed_calls.append(kwargs)
            assert embed_handler is not None
            return await embed_handler(kwargs)

        self.chat = SimpleNamespace(completions=SimpleNamespace(create=_create_chat))
        self.embeddings = SimpleNamespace(create=_create_embed)

    async def close(self) -> None:
        self.closed = True


def test_llm_settings_single_default_fallback_and_opt_in_embed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default env settings resolve REASONING/FAST/JUDGE while keeping EMBED opt-in."""
    default_key = _dummy_key("default")
    monkeypatch.setenv("DATAPILOT_LLM_BASE_URL", "https://llm.internal.example/v1")
    monkeypatch.setenv("DATAPILOT_LLM_API_KEY", default_key)
    monkeypatch.setenv("DATAPILOT_LLM_MODEL", "qwen-max")
    monkeypatch.setenv("DATAPILOT_LLM_EMBED_MODEL", "   ")
    monkeypatch.setenv("DATAPILOT_LLM_UNRELATED", "ignored")

    settings = LlmSettings()
    assert settings.is_embed_configured is False
    for role in (ModelRole.REASONING, ModelRole.FAST, ModelRole.JUDGE):
        cfg = settings.resolve_role(role)
        assert cfg.role is role
        assert cfg.base_url == "https://llm.internal.example/v1"
        assert cfg.model == "qwen-max"
        assert cfg.api_key.get_secret_value() == default_key

    with pytest.raises(FailClosedError) as exc_info:
        settings.resolve_role(ModelRole.EMBED)
    assert exc_info.value.code == "LLM_ROLE_NOT_CONFIGURED"
    assert exc_info.value.details["role"] == "embed"
    assert "model" in exc_info.value.details["missing_fields"]


def test_llm_settings_per_role_overrides_and_embed_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Role-specific env vars override only their own role without bleeding into others."""
    default_key = _dummy_key("default")
    judge_key = _dummy_key("judge")
    monkeypatch.setenv("DATAPILOT_LLM_BASE_URL", "https://default.example/v1")
    monkeypatch.setenv("DATAPILOT_LLM_API_KEY", default_key)
    monkeypatch.setenv("DATAPILOT_LLM_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("DATAPILOT_LLM_JUDGE_MODEL", "gpt-4o")
    monkeypatch.setenv("DATAPILOT_LLM_JUDGE_BASE_URL", "https://judge.example/v1")
    monkeypatch.setenv("DATAPILOT_LLM_JUDGE_API_KEY", judge_key)
    monkeypatch.setenv("DATAPILOT_LLM_EMBED_MODEL", "text-embedding-3-small")

    settings = LlmSettings()
    assert settings.is_embed_configured is True

    fast_cfg = settings.resolve_role(ModelRole.FAST)
    assert fast_cfg.base_url == "https://default.example/v1"
    assert fast_cfg.model == "gpt-4o-mini"
    assert fast_cfg.api_key.get_secret_value() == default_key

    judge_cfg = settings.resolve_role(ModelRole.JUDGE)
    assert judge_cfg.base_url == "https://judge.example/v1"
    assert judge_cfg.model == "gpt-4o"
    assert judge_cfg.api_key.get_secret_value() == judge_key

    embed_cfg = settings.resolve_role(ModelRole.EMBED)
    assert embed_cfg.base_url == "https://default.example/v1"
    assert embed_cfg.api_key.get_secret_value() == default_key
    assert embed_cfg.model == "text-embedding-3-small"


def test_llm_settings_embed_requires_endpoint_and_key() -> None:
    """Setting only embed_model without resolvable base_url/api_key keeps embed disabled."""
    partial = LlmSettings(embed_model="bge-m3", base_url="https://embed.example/v1")
    assert partial.is_embed_configured is False
    with pytest.raises(FailClosedError) as exc_info:
        partial.resolve_role(ModelRole.EMBED)
    assert exc_info.value.code == "LLM_ROLE_NOT_CONFIGURED"
    assert exc_info.value.details["missing_fields"] == ("api_key",)


def test_secret_redaction_in_config_router_and_errors() -> None:
    """API keys must never leak in repr(), str(), model_dump(), or translated exceptions."""
    secret = _synthetic_sk_token("redaction")
    endpoint = RoleEndpointConfig(
        role=ModelRole.REASONING,
        base_url="https://llm.example/v1",
        api_key=SecretStr(secret),
        model="gpt-4o",
    )
    assert secret not in repr(endpoint)
    assert secret not in str(endpoint)
    dumped = endpoint.model_dump()
    assert secret not in str(dumped)
    assert dumped["api_key"] == "**********"
    assert endpoint.model_dump(mode="json")["api_key"] == "**********"

    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(secret),
        model="gpt-4o",
    )
    assert secret not in repr(settings)
    assert secret not in str(settings)
    assert secret not in str(settings.model_dump())
    assert settings.model_dump()["api_key"] == "**********"

    router = LlmRouter(settings)
    assert secret not in repr(router)
    assert secret not in str(router)

    with pytest.raises(ValidationError):
        RoleEndpointConfig(
            role=ModelRole.FAST,
            base_url="  ",
            api_key=SecretStr(_dummy_key("valid")),
            model="m",
        )
    with pytest.raises(ValidationError):
        RoleEndpointConfig(
            role=ModelRole.FAST,
            base_url="https://llm.example/v1",
            api_key=SecretStr("   "),
            model="m",
        )


async def test_embed_if_configured_returns_none_with_zero_http_calls() -> None:
    """Unconfigured EMBED degrades cleanly without instantiating any SDK client."""
    factory_calls: list[RoleEndpointConfig] = []

    def _factory(ep: RoleEndpointConfig) -> _FakeAsyncClient:
        factory_calls.append(ep)
        return _FakeAsyncClient()

    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("chat")),
        model="gpt-4o-mini",
    )
    router = LlmRouter(settings, client_factory=_factory, retry_base_delay_sec=0.0)
    assert router.is_embed_configured is False
    assert await router.embed_if_configured(["metric revenue"]) is None
    assert factory_calls == []

    with pytest.raises(FailClosedError) as exc_info:
        await router.embed(["metric revenue"])
    assert exc_info.value.code == "EMBED_NOT_CONFIGURED"
    assert factory_calls == []


async def test_embed_orders_vectors_and_supports_embed_if_configured() -> None:
    """Configured EMBED sorts out-of-order response indices and matches EmbeddingProvider."""
    fake_client = _FakeAsyncClient(
        embed_handler=lambda _kw: _async_return(
            _embed_response([(1, [0.4, 0.5, 0.6]), (0, [0.1, 0.2, 0.3])])
        )
    )
    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("embed")),
        embed_model="text-embedding-3-small",
    )
    router = LlmRouter(settings, client_factory=lambda _ep: fake_client, retry_base_delay_sec=0.0)
    assert router.is_embed_configured is True

    result = await router.embed(["alpha", "beta"])
    assert result.model == "text-embedding-3-small"
    assert result.dimensions == 3
    assert result.vectors == ((0.1, 0.2, 0.3), (0.4, 0.5, 0.6))
    assert result.prompt_tokens == 12

    plain_vectors = await router.embed_if_configured(["alpha", "beta"])
    assert plain_vectors == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]

    empty = await router.embed([])
    assert empty.vectors == ()
    assert empty.dimensions == 0
    assert len(fake_client.embed_calls) == 2

    with pytest.raises(FailClosedError) as exc_info:
        await router.chat(ModelRole.EMBED, [LlmMessage(role="user", content="hi")])
    assert exc_info.value.code == "LLM_INVALID_ROLE_OPERATION"

    await router.aclose()
    assert fake_client.closed is True


async def test_chat_retries_transient_429_and_timeout_then_succeeds() -> None:
    """Transient 429 and timeout errors retry via tenacity and succeed on attempt 2."""
    attempts_429 = 0

    async def _flaky_429(_kwargs: dict[str, Any]) -> Any:
        nonlocal attempts_429
        attempts_429 += 1
        if attempts_429 == 1:
            raise openai.RateLimitError(
                "rate limit reached", response=_http_response(429), body=None
            )
        return _chat_response(content="recovered after 429", model="gpt-4o")

    attempts_timeout = 0

    async def _flaky_timeout(_kwargs: dict[str, Any]) -> Any:
        nonlocal attempts_timeout
        attempts_timeout += 1
        if attempts_timeout == 1:
            raise openai.APITimeoutError(request=_http_request())
        return _chat_response(content="recovered after timeout", model="gpt-4o-mini")

    clients = {
        ModelRole.REASONING: _FakeAsyncClient(chat_handler=_flaky_429),
        ModelRole.FAST: _FakeAsyncClient(chat_handler=_flaky_timeout),
    }
    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("retry")),
        model="gpt-4o-mini",
        reasoning_model="gpt-4o",
        max_retries=2,
    )
    router = LlmRouter(
        settings,
        client_factory=lambda ep: clients[ep.role],
        retry_base_delay_sec=0.0,
    )

    res_429 = await router.chat(
        ModelRole.REASONING, [LlmMessage(role="user", content="analyze spend")]
    )
    assert attempts_429 == 2
    assert res_429.content == "recovered after 429"
    assert res_429.role is ModelRole.REASONING
    assert res_429.total_tokens == 22

    res_timeout = await router.chat(
        ModelRole.FAST, [{"role": "user", "content": "classify intent"}]
    )
    assert attempts_timeout == 2
    assert res_timeout.content == "recovered after timeout"
    assert res_timeout.role is ModelRole.FAST


async def test_chat_exhausted_retries_raises_retryable_transient_error() -> None:
    """Exhausting tenacity retries raises RetryableTransientError directly."""
    attempts = 0

    async def _always_503(_kwargs: dict[str, Any]) -> Any:
        nonlocal attempts
        attempts += 1
        raise openai.InternalServerError(
            "upstream unavailable", response=_http_response(503), body=None
        )

    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("transient")),
        model="gpt-4o-mini",
        max_retries=2,
    )
    router = LlmRouter(
        settings,
        client_factory=lambda _ep: _FakeAsyncClient(chat_handler=_always_503),
        retry_base_delay_sec=0.0,
    )
    with pytest.raises(RetryableTransientError) as exc_info:
        await router.chat(ModelRole.FAST, [LlmMessage(role="user", content="ping")])
    assert attempts == 3
    assert exc_info.value.disposition is FailureDisposition.RETRYABLE_TRANSIENT
    assert exc_info.value.code == "LLM_TRANSIENT_ERROR"


async def test_chat_401_auth_and_400_bad_request_do_not_retry_and_redact_key() -> None:
    """401/403 map immediately to FailClosedError (0 retries) without leaking key in tracebacks."""
    secret = _synthetic_sk_token("auth")
    auth_attempts = 0
    embed_auth_attempts = 0
    forbidden_attempts = 0
    bad_req_attempts = 0

    async def _auth_fail(_kwargs: dict[str, Any]) -> Any:
        nonlocal auth_attempts
        auth_attempts += 1
        raise openai.AuthenticationError(
            f"Incorrect API key provided: {secret} (Authorization: Bearer {secret})",
            response=_http_response(401),
            body=None,
        )

    async def _embed_auth_fail(_kwargs: dict[str, Any]) -> Any:
        nonlocal embed_auth_attempts
        embed_auth_attempts += 1
        raise openai.AuthenticationError(
            f"Invalid embed key: {secret}",
            response=_http_response(401, "/v1/embeddings"),
            body=None,
        )

    async def _forbidden_fail(_kwargs: dict[str, Any]) -> Any:
        nonlocal forbidden_attempts
        forbidden_attempts += 1
        raise openai.PermissionDeniedError(
            "forbidden model access", response=_http_response(403), body=None
        )

    async def _bad_req(_kwargs: dict[str, Any]) -> Any:
        nonlocal bad_req_attempts
        bad_req_attempts += 1
        raise openai.BadRequestError("invalid tool schema", response=_http_response(400), body=None)

    clients = {
        ModelRole.REASONING: _FakeAsyncClient(chat_handler=_auth_fail),
        ModelRole.FAST: _FakeAsyncClient(chat_handler=_forbidden_fail),
        ModelRole.JUDGE: _FakeAsyncClient(chat_handler=_bad_req),
        ModelRole.EMBED: _FakeAsyncClient(embed_handler=_embed_auth_fail),
    }
    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(secret),
        model="gpt-4o",
        embed_model="text-embedding-3-small",
        max_retries=3,
    )
    router = LlmRouter(
        settings,
        client_factory=lambda ep: clients[ep.role],
        retry_base_delay_sec=0.0,
    )

    with pytest.raises(FailClosedError) as auth_exc:
        await router.chat(ModelRole.REASONING, [LlmMessage(role="user", content="hello")])
    assert auth_attempts == 1
    assert auth_exc.value.code == "LLM_AUTH_ERROR"
    assert auth_exc.value.disposition is FailureDisposition.FAIL_CLOSED
    assert auth_exc.value.__cause__ is None
    assert secret not in str(auth_exc.value)
    assert secret not in "".join(traceback.format_exception(auth_exc.value))
    assert "**********" in str(auth_exc.value)

    with pytest.raises(FailClosedError) as embed_auth_exc:
        await router.embed(["hello"])
    assert embed_auth_attempts == 1
    assert embed_auth_exc.value.code == "LLM_AUTH_ERROR"
    assert embed_auth_exc.value.__cause__ is None
    assert secret not in str(embed_auth_exc.value)
    assert secret not in "".join(traceback.format_exception(embed_auth_exc.value))

    with pytest.raises(FailClosedError) as forb_exc:
        await router.chat(ModelRole.FAST, [LlmMessage(role="user", content="hello")])
    assert forbidden_attempts == 1
    assert forb_exc.value.code == "LLM_AUTH_ERROR"

    with pytest.raises(RecoverableToolError) as bad_exc:
        await router.chat(ModelRole.JUDGE, [LlmMessage(role="user", content="judge")])
    assert bad_req_attempts == 1
    assert bad_exc.value.code == "LLM_BAD_REQUEST"
    assert bad_exc.value.disposition is FailureDisposition.RECOVERABLE_TOOL


async def test_embed_retries_transient_and_rejects_malformed_responses() -> None:
    """Embed retries transient 429/connection errors and rejects empty/mismatched vectors."""
    attempts = 0

    async def _flaky_embed(_kwargs: dict[str, Any]) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise openai.APIConnectionError(request=_http_request("/v1/embeddings"))
        return _embed_response([(0, [0.25, 0.75])], prompt_tokens=None)

    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("embed-retry")),
        embed_model="text-embedding-3-small",
        max_retries=2,
    )
    router = LlmRouter(
        settings,
        client_factory=lambda _ep: _FakeAsyncClient(embed_handler=_flaky_embed),
        retry_base_delay_sec=0.0,
    )
    res = await router.embed(["留存率定义"])
    assert attempts == 2
    assert res.dimensions == 2
    assert res.prompt_tokens > 0

    bad_router = LlmRouter(
        settings,
        client_factory=lambda _ep: _FakeAsyncClient(
            embed_handler=lambda _kw: _async_return(_embed_response([(0, [0.1, 0.2]), (1, [0.3])]))
        ),
        retry_base_delay_sec=0.0,
    )
    with pytest.raises(RecoverableToolError) as exc_info:
        await bad_router.embed(["a", "b"])
    assert exc_info.value.code == "LLM_INVALID_RESPONSE"


async def test_chat_rejects_empty_messages_and_empty_choices() -> None:
    """Boundary checks reject empty input messages and empty upstream completion choices."""
    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("boundary")),
        model="gpt-4o-mini",
    )
    empty_resp = SimpleNamespace(model="gpt-4o-mini", choices=[], usage=None)
    router = LlmRouter(
        settings,
        client_factory=lambda _ep: _FakeAsyncClient(
            chat_handler=lambda _kw: _async_return(empty_resp)
        ),
        retry_base_delay_sec=0.0,
    )
    with pytest.raises(RecoverableToolError) as empty_in:
        await router.chat(ModelRole.FAST, [])
    assert empty_in.value.code == "LLM_BAD_REQUEST"

    with pytest.raises(RecoverableToolError) as empty_out:
        await router.chat(ModelRole.FAST, [LlmMessage(role="user", content="hi")])
    assert empty_out.value.code == "LLM_EMPTY_RESPONSE"


async def test_chat_parses_tool_calls_forwards_options_and_estimates_missing_usage() -> None:
    """Tool calls parse cleanly and missing usage falls back to real TokenCounter."""
    fake_tc = SimpleNamespace(
        id="call_001",
        function=SimpleNamespace(
            name="run_warehouse_sql",
            arguments='{"sql":"SELECT dt, SUM(spend) FROM ads GROUP BY dt"}',
        ),
    )
    fake_client = _FakeAsyncClient(
        chat_handler=lambda _kw: _async_return(
            _chat_response(
                content="",
                model="deepseek-chat",
                tool_calls=[fake_tc],
                usage=None,
                finish_reason="tool_calls",
            )
        )
    )
    settings = LlmSettings(
        base_url="https://llm.example/v1",
        api_key=SecretStr(_dummy_key("tools")),
        model="deepseek-chat",
    )
    router = LlmRouter(settings, client_factory=lambda _ep: fake_client, retry_base_delay_sec=0.0)
    tools = [{"type": "function", "function": {"name": "run_warehouse_sql", "parameters": {}}}]
    result = await router.chat(
        ModelRole.REASONING,
        [
            LlmMessage(role="system", content="You are an analyst.", name="sys"),
            LlmMessage(role="user", content="统计近7天美国投放花费"),
        ],
        tools=tools,
        response_format={"type": "json_object"},
        temperature=0.2,
        max_tokens=512,
    )
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0].id == "call_001"
    assert result.tool_calls[0].name == "run_warehouse_sql"
    assert '"SELECT dt' in result.tool_calls[0].arguments_json
    assert result.finish_reason == "tool_calls"
    assert result.prompt_tokens > 0
    assert result.total_tokens == result.prompt_tokens + result.completion_tokens

    sent = fake_client.chat_calls[0]
    assert sent["model"] == "deepseek-chat"
    assert sent["tools"] == tools
    assert sent["response_format"] == {"type": "json_object"}
    assert sent["temperature"] == 0.2
    assert sent["max_tokens"] == 512
    assert sent["messages"][0]["name"] == "sys"
    assert "tool_call_id" not in sent["messages"][0]


def test_token_counter_real_tiktoken_chinese_vs_english_and_messages() -> None:
    """Real tiktoken counts Chinese tokens far more accurately than naive len/4."""
    counter = TokenCounter()
    chinese_text = (
        "请分析最近三十天美国市场谷歌广告投放花费与首月会员订阅净收入的环比变化趋势及归因拆解"
    )
    english_text = (
        "Analyze the month-over-month trend and attribution breakdown of US Google Ads spend "
        "versus first-month app subscription net revenue over the last thirty days."
    )
    zh_tokens = counter.count_text(chinese_text, model="deepseek-chat")
    en_tokens = counter.count_text(english_text, model="gpt-4")
    naive_zh_estimate = len(chinese_text) / 4

    assert counter.count_text("") == 0
    assert zh_tokens > naive_zh_estimate * 3
    assert en_tokens > 0
    assert counter.count_text("special marker <|endoftext|> handled safely") > 0

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "你是企业级数据分析助手。", "name": "datapilot"},
        {"role": "user", "content": chinese_text},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "sql", "arguments": "{}"}}],
        },
    ]
    msg_tokens = counter.count_messages(messages, model="deepseek-chat")
    assert msg_tokens > zh_tokens + counter.count_text("你是企业级数据分析助手。")
    assert counter.count_text(english_text, model="gpt-4o") > 0
    assert counter.count_messages([]) == 0


def test_context_budget_folding_threshold_and_protected_bucket_guard() -> None:
    """Context budget triggers folding at 60%, preserves protected tokens, separates char cap."""
    below = check_context_budget(
        protected_tokens=2_000, history_tokens=3_900, max_context_tokens=10_000
    )
    assert below.total_tokens == 5_900
    assert below.utilization_ratio == pytest.approx(0.59)
    assert below.should_fold is False
    assert below.available_history_tokens == 4_100
    assert below.single_tool_char_limit == 8_000

    at_threshold = check_context_budget(
        protected_tokens=2_000, history_tokens=4_000, max_context_tokens=10_000
    )
    assert at_threshold.utilization_ratio == pytest.approx(0.60)
    assert at_threshold.should_fold is True
    assert at_threshold.available_history_tokens == 4_000

    overflow_history = check_context_budget(
        protected_tokens=2_500, history_tokens=8_500, max_context_tokens=10_000
    )
    assert overflow_history.should_fold is True
    assert overflow_history.available_history_tokens == 0
    assert overflow_history.protected_tokens == 2_500

    with pytest.raises(RecoverableToolError) as exc_info:
        check_context_budget(protected_tokens=10_000, history_tokens=0, max_context_tokens=10_000)
    assert exc_info.value.code == "PROTECTED_CONTEXT_EXCEEDS_WINDOW"

    with pytest.raises(ValueError):
        check_context_budget(protected_tokens=-1, history_tokens=0, max_context_tokens=10_000)
    with pytest.raises(ValueError):
        check_context_budget(protected_tokens=100, history_tokens=0, max_context_tokens=0)
    with pytest.raises(ValueError):
        check_context_budget(
            protected_tokens=100,
            history_tokens=0,
            max_context_tokens=10_000,
            fold_threshold_ratio=1.5,
        )


async def _async_return(value: Any) -> Any:
    return value
