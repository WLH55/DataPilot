"""Unit tests for observability redaction, daily/size gzip rotation, and structlog pipeline."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from datapilot.observability import (
    LoggingConfig,
    bind_log_context,
    bound_log_context,
    configure_logging,
    get_logger,
    reset_logging,
)
from datapilot.observability import rotation as rotation_mod
from datapilot.observability.redaction import (
    QUESTION_LIMIT,
    REDACTED,
    SQL_LIMIT,
    is_sensitive_key,
    redact_and_truncate_processor,
    scrub_secrets,
)
from datapilot.observability.rotation import DailySizeRotatingFileHandler


def test_redaction_scrubs_sensitive_keys_inline_secrets_and_preserves_token_counts() -> None:
    assert is_sensitive_key("password") is True
    assert is_sensitive_key("encrypted_password") is True
    assert is_sensitive_key("api_key") is True
    assert is_sensitive_key("Authorization") is True
    assert is_sensitive_key("admin_token") is True
    assert is_sensitive_key("token") is True
    # Non-secret LLM usage metrics MUST NOT be redacted
    assert is_sensitive_key("prompt_tokens") is False
    assert is_sensitive_key("completion_tokens") is False
    assert is_sensitive_key("total_tokens") is False

    fake_sk = "sk-" + "a" * 24  # secret-scan: allow-test-fixture
    fake_ghp = "ghp_" + "9" * 32  # secret-scan: allow-test-fixture
    fake_dsn = "postgresql+psycopg://postgres:SuperSecret99@127.0.0.1:5432/datapilot"
    event: dict[str, Any] = {
        "ts": "2026-12-31T17:00:00+08:00",
        "level": "error",
        "event": f"Request failed with Bearer tok_secret_12345 and {fake_sk}",
        "api_key": fake_sk,
        "prompt_tokens": 1200,
        "nested": {
            "Authorization": "Bearer secret_header_val",
            "dsn": fake_dsn,
            "items": [f"token leaked {fake_ghp}"],
        },
        "exception": f"ValueError: failed connecting to {fake_dsn} with api_key={fake_sk}",
    }

    cleaned = redact_and_truncate_processor(None, "error", event)
    assert cleaned["api_key"] == REDACTED
    assert cleaned["prompt_tokens"] == 1200
    assert "tok_secret_12345" not in cleaned["event"]
    assert fake_sk not in cleaned["event"]
    assert "Bearer ***" in cleaned["event"]
    assert cleaned["nested"]["Authorization"] == REDACTED
    assert "SuperSecret99" not in cleaned["nested"]["dsn"]
    assert "postgres:***@127.0.0.1:5432/datapilot" in cleaned["nested"]["dsn"]
    assert fake_ghp not in cleaned["nested"]["items"][0]
    assert "SuperSecret99" not in cleaned["exception"]
    assert fake_sk not in cleaned["exception"]


def test_truncation_bounds_question_and_sql_fields() -> None:
    long_q = "为什么上周美区ROAS下跌" * 30
    long_sql = "SELECT " + ", ".join(f"col_{i}" for i in range(300)) + " FROM ads_table"
    event: dict[str, Any] = {
        "event": "agent.turn.start",
        "question": long_q,
        "sql": long_sql,
        "rewritten_sql": long_sql,
    }
    cleaned = redact_and_truncate_processor(None, "info", event)
    assert cleaned["question"].endswith("...(truncated)")
    assert len(cleaned["question"]) == QUESTION_LIMIT + len("...(truncated)")
    assert cleaned["sql"].endswith("...(truncated)")
    assert len(cleaned["sql"]) == SQL_LIMIT + len("...(truncated)")
    assert cleaned["rewritten_sql"].endswith("...(truncated)")
    assert scrub_secrets("SELECT 1") == "SELECT 1"


def test_daily_and_size_rotation_compresses_prunes_and_fails_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_dt = datetime(2026, 12, 30, 23, 59, 0).astimezone()
    monkeypatch.setattr(rotation_mod, "_local_now", lambda: current_dt)

    # Pre-seed an expired archive older than 2-day retention
    expired = tmp_path / "app.2026-12-20.jsonl.gz"
    with gzip.open(expired, "wt", encoding="utf-8") as fh:
        fh.write('{"event":"old"}\n')

    handler = DailySizeRotatingFileHandler(
        tmp_path / "app.jsonl",
        max_bytes=120,
        retention_days=2,
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.rotation.case")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        # 1. Size-triggered rollover on same calendar day (2026-12-30)
        logger.info('{"seq":1,"msg":"' + "x" * 70 + '"}')
        logger.info('{"seq":2,"msg":"' + "y" * 70 + '"}')

        size_gz = tmp_path / "app.2026-12-30.1.jsonl.gz"
        assert size_gz.exists()
        with gzip.open(size_gz, "rt", encoding="utf-8") as fh:
            assert '"seq":1' in fh.read()
        # Expired archive is pruned during rollover
        assert not expired.exists()

        # 2. Midnight date rollover to 2026-12-31
        current_dt = datetime(2026, 12, 31, 8, 30, 0).astimezone()
        logger.info('{"seq":3,"msg":"morning"}')

        second_gz = tmp_path / "app.2026-12-30.2.jsonl.gz"
        assert second_gz.exists()
        with gzip.open(second_gz, "rt", encoding="utf-8") as fh:
            assert '"seq":2' in fh.read()
        active_text = (tmp_path / "app.jsonl").read_text(encoding="utf-8")
        assert '"seq":3' in active_text

        # 3. Fail-open resilience on OSError during rollover preserves the triggering record
        def _boom(*_args: Any, **_kwargs: Any) -> None:
            raise PermissionError("simulated win32 lock")

        monkeypatch.setattr(handler, "_do_rollover", _boom)
        current_dt = datetime(2027, 1, 1, 9, 0, 0).astimezone()
        logger.info('{"seq":4,"msg":"after_lock"}')
        err_out = capsys.readouterr().err
        assert "simulated win32 lock" in err_out
        assert '"seq":4' in (tmp_path / "app.jsonl").read_text(encoding="utf-8")
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_midnight_rollover_uses_unsequenced_archive_when_no_size_rollover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_dt = datetime(2026, 12, 30, 12, 0, 0).astimezone()
    monkeypatch.setattr(rotation_mod, "_local_now", lambda: current_dt)

    handler = DailySizeRotatingFileHandler(tmp_path / "app.jsonl", max_bytes=10_000)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.rotation.midnight")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.info('{"day":"30"}')
        current_dt = datetime(2026, 12, 31, 0, 1, 0).astimezone()
        logger.info('{"day":"31"}')

        daily_gz = tmp_path / "app.2026-12-30.jsonl.gz"
        assert daily_gz.exists()
        with gzip.open(daily_gz, "rt", encoding="utf-8") as fh:
            assert '"day":"30"' in fh.read()
    finally:
        logger.removeHandler(handler)
        handler.close()


def test_configure_logging_dual_files_formats_stdlib_capture_and_idempotency(
    tmp_path: Path,
) -> None:
    buf = io.StringIO()
    cfg = LoggingConfig(
        env="dev",
        level="INFO",
        log_dir=str(tmp_path),
        log_format="auto",
        console_stream=buf,
    )
    # Calling configure_logging twice must stay idempotent (no duplicate records)
    configure_logging(cfg)
    configure_logging(cfg)

    log = get_logger("datapilot.test.pipeline")
    stdlib_log = logging.getLogger("uvicorn.error")
    access_log = logging.getLogger("uvicorn.access")

    with bound_log_context(request_id="req_abc123", path="/api/v1/agent/ask"):
        log.info("sql.executed", datasource="doris_bi", note="美区ROAS查询", duration_ms=42)
        log.warning("llm.call.retry", attempt=2, status_code=429)
        stdlib_log.error("Uvicorn worker error with Bearer secret_uv_token")
        access_log.info("127.0.0.1 - GET /should-be-silenced")

    reset_logging()

    app_lines = [
        json.loads(line)
        for line in (tmp_path / "app.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    error_lines = [
        json.loads(line)
        for line in (tmp_path / "error.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    # Exact 3 records in app.jsonl (no duplicates, uvicorn.access silenced)
    assert len(app_lines) == 3
    assert app_lines[0]["event"] == "sql.executed"
    assert app_lines[0]["request_id"] == "req_abc123"
    assert app_lines[0]["path"] == "/api/v1/agent/ask"
    assert app_lines[0]["note"] == "美区ROAS查询"
    # Verify UTF-8 raw Chinese in file (not \uXXXX escaped)
    raw_app_text = (tmp_path / "app.jsonl").read_text(encoding="utf-8")
    assert "美区ROAS查询" in raw_app_text

    # error.jsonl receives ONLY WARNING+ (2 records) with redacted secret
    assert len(error_lines) == 2
    assert error_lines[0]["event"] == "llm.call.retry"
    assert "secret_uv_token" not in error_lines[1]["event"]
    assert "Bearer ***" in error_lines[1]["event"]

    # dev console output is human-readable (not raw JSON object per line)
    console_out = buf.getvalue()
    assert "sql.executed" in console_out
    assert "should-be-silenced" not in console_out

    # prod auto renders JSONL directly to console too
    prod_buf = io.StringIO()
    configure_logging(
        LoggingConfig(env="prod", level="INFO", log_dir=None, console_stream=prod_buf)
    )
    get_logger("datapilot.prod").info("prod.ping", label="中文测试")
    reset_logging()
    prod_record = json.loads(prod_buf.getvalue().strip())
    assert prod_record["event"] == "prod.ping"
    assert prod_record["label"] == "中文测试"


async def test_log_context_propagates_and_isolates_across_asyncio_tasks(tmp_path: Path) -> None:
    configure_logging(
        LoggingConfig(
            env="prod",
            level="INFO",
            log_dir=str(tmp_path),
            console_stream=io.StringIO(),
        )
    )
    log = get_logger("datapilot.test.async")

    async def _worker(req_id: str, session_id: str) -> None:
        with bound_log_context(request_id=req_id, path="/api/v1/agent/ask/stream"):
            bind_log_context(session_id=session_id)

            async def _spawned_child() -> None:
                await asyncio.sleep(0.01)
                log.info("child.step", marker=req_id)

            child_task = asyncio.create_task(_spawned_child())
            await child_task

    await asyncio.gather(
        _worker("req_task_a", "sess_a"),
        _worker("req_task_b", "sess_b"),
    )
    reset_logging()

    records = [
        json.loads(line)
        for line in (tmp_path / "app.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    by_marker = {r["marker"]: r for r in records}
    assert by_marker["req_task_a"]["request_id"] == "req_task_a"
    assert by_marker["req_task_a"]["session_id"] == "sess_a"
    assert by_marker["req_task_b"]["request_id"] == "req_task_b"
    assert by_marker["req_task_b"]["session_id"] == "sess_b"


async def test_http_middleware_and_sse_agent_turn_share_context_and_record_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    from fastapi import APIRouter
    from sqlalchemy.ext.asyncio import create_async_engine

    from datapilot.agent import AgentRunner, DomainSummary, InMemorySessionStore
    from datapilot.api.app import create_app
    from datapilot.api.deps import ApiServices
    from datapilot.api.routes import agent as agent_routes
    from datapilot.api.settings import ApiSettings
    from datapilot.data.executor import SafeQueryExecutor
    from datapilot.data.guardrails import GuardrailContext
    from datapilot.llm.chat import LlmRoleConfig, ModelRouter, OpenAIChatClient
    from datapilot.semantic.join_graph import JoinPathsResult
    from datapilot.semantic.proposal_store import SemanticProposalStore
    from datapilot.semantic.retriever import AccessScope, RetrievalResult, SemanticRetriever
    from datapilot.semantic.store import SemanticAssetStore
    from datapilot.semantic.warehouse_store import WarehouseSyncStore

    class _FakeChoice:
        def __init__(self, text: str) -> None:
            self.finish_reason = "stop"
            self.message = type("Msg", (), {"content": text, "tool_calls": None})()

    class _FakeResp:
        def __init__(self, text: str) -> None:
            self.model = "test-model"
            self.choices = [_FakeChoice(text)]
            self.usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}

    class _FakeOpenAIClient:
        def __init__(self, outcomes: list[Any]) -> None:
            self._outcomes = list(outcomes)
            self.chat = self
            self.completions = self

        async def create(self, **_kwargs: Any) -> Any:
            nxt = self._outcomes.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    fake_err_key = "sk-" + "fake" + "12345678901234567890"

    class _RateLimitError(Exception):
        def __init__(self) -> None:
            super().__init__(f"rate limit with {fake_err_key}")
            self.status_code = 429

    class _MinimalPorts:
        async def list_published_domains(self, _scope: AccessScope) -> list[DomainSummary]:
            return [DomainSummary(code="ads", name="投放")]

        async def retrieve_context(self, *_a: Any, **_kw: Any) -> RetrievalResult:
            raise AssertionError("not called")

        async def expand_table(self, *_a: Any, **_kw: Any) -> Any:
            raise AssertionError("not called")

        async def find_join_paths(self, *_a: Any, **_kw: Any) -> JoinPathsResult:
            raise AssertionError("not called")

        async def run_warehouse_sql(self, *_a: Any, **_kw: Any) -> Any:
            raise AssertionError("not called")

        async def run_duckdb_sql(self, *_a: Any, **_kw: Any) -> Any:
            raise AssertionError("not called")

        async def rebuild_guardrail_context(self, *_a: Any, **_kw: Any) -> GuardrailContext:
            return GuardrailContext(access_scope=AccessScope())

        async def get_current_watermarks(self, _refs: Any) -> dict[str, str | None]:
            return {}

        async def save_data_object_parquet(self, *_a: Any, **_kw: Any) -> str:
            return ""

        async def read_data_object_rows(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def delete_data_object_parquet(self, session_id: str, obj_id: str) -> bool:
            del session_id, obj_id
            return False

    async def _no_sleep(_sec: float) -> None:
        return None

    fake_api_key = "sk-" + "z" * 24  # secret-scan: allow-test-fixture
    llm_cfg = LlmRoleConfig(
        base_url="https://example.invalid/v1",
        api_key=fake_api_key,
        model="test-model",
        max_retries=1,
    )
    fake_client = _FakeOpenAIClient(
        [_FakeResp("好的，这是直接回复"), _RateLimitError(), _RateLimitError()]
    )
    chat_client = OpenAIChatClient(llm_cfg, client=fake_client, sleep_fn=_no_sleep)
    router = ModelRouter(reasoning=chat_client)
    runner = AgentRunner(
        router=router,
        ports=_MinimalPorts(),
        session_store=InMemorySessionStore(),
    )

    engine = create_async_engine("postgresql+psycopg://postgres@127.0.0.1:5432/unused")
    settings = ApiSettings(
        env="dev",
        dev_allow_anonymous=True,
        log_dir=str(tmp_path),
    )
    asset_store = SemanticAssetStore(engine)
    warehouse_store = WarehouseSyncStore(engine)
    services = ApiServices(
        settings=settings,
        engine=engine,
        asset_store=asset_store,
        warehouse_store=warehouse_store,
        proposal_store=SemanticProposalStore(engine),
        retriever=SemanticRetriever(engine),
        executor=SafeQueryExecutor(),
        owns_engine=False,
    )
    monkeypatch.setattr(agent_routes, "build_agent_runner", lambda _svc: runner)

    app = create_app(services=services)
    boom_router = APIRouter()

    @boom_router.get("/api/v1/test-boom")
    async def _boom() -> dict[str, str]:
        raise RuntimeError("boom with Bearer secret_crash_tok")

    app.include_router(boom_router)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. /api/v1/health 200 must be skipped in http.request.done
        r_health = await client.get("/api/v1/health", headers={"X-Request-ID": "req_health01"})
        assert r_health.status_code == 200

        # 2. Successful SSE Agent turn propagates request_id, path, actor, session_id
        r_ok = await client.post(
            "/api/v1/agent/ask/stream",
            headers={"X-Request-ID": "req_trace01", "X-Actor": "alice"},
            json={"question": "你好", "rls_bypass": True, "enable_visualization": False},
        )
        assert r_ok.status_code == 200
        assert "event: final" in r_ok.text

        # 3. Failed SSE Agent turn emits llm.call.retry + llm.call.failed + agent.turn.failed
        r_fail = await client.post(
            "/api/v1/agent/ask/stream",
            headers={"X-Request-ID": "req_fail02", "X-Actor": "bob"},
            json={"question": "触发限流", "rls_bypass": True, "enable_visualization": False},
        )
        assert r_fail.status_code == 200
        assert "UPSTREAM_LLM_ERROR" in r_fail.text

        # 4. Unhandled 500 logs api.unhandled_exception with redacted traceback
        r_500 = await client.get("/api/v1/test-boom", headers={"X-Request-ID": "req_500err"})
        assert r_500.status_code == 500

    await engine.dispose()
    reset_logging()

    app_records = [
        json.loads(line)
        for line in (tmp_path / "app.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    err_records = [
        json.loads(line)
        for line in (tmp_path / "error.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    # /api/v1/health 200 skipped
    assert not any(r.get("request_id") == "req_health01" for r in app_records)

    # Successful trace shares request_id, path, actor across HTTP, Agent, and LLM
    ok_trace = [r for r in app_records if r.get("request_id") == "req_trace01"]
    ok_events = {r["event"] for r in ok_trace}
    expected_ok = {"http.request.done", "agent.turn.start", "llm.call.done", "agent.turn.done"}
    assert expected_ok <= ok_events
    llm_ok = next(r for r in ok_trace if r["event"] == "llm.call.done")
    assert llm_ok["role"] == "reasoning"
    assert llm_ok["path"] == "/api/v1/agent/ask/stream"
    assert llm_ok["actor"] == "alice"
    assert llm_ok["prompt_tokens"] == 100
    assert llm_ok["duration_ms"] >= 0
    # Verify async actor dependency persists into http.request.done (not lost in threadpool)
    http_ok = next(r for r in ok_trace if r["event"] == "http.request.done")
    assert http_ok["actor"] == "alice"

    # Failed trace lands in error.jsonl with retry + failed LLM + failed turn, zero secret leaks
    fail_errs = [r for r in err_records if r.get("request_id") == "req_fail02"]
    fail_events = {r["event"] for r in fail_errs}
    assert {"llm.call.retry", "llm.call.failed", "agent.turn.failed"} <= fail_events
    raw_err_text = (tmp_path / "error.jsonl").read_text(encoding="utf-8")
    assert fake_api_key not in raw_err_text
    assert fake_err_key not in raw_err_text
    assert "secret_crash_tok" not in raw_err_text
    assert any(
        r.get("request_id") == "req_500err" and r.get("event") == "api.unhandled_exception"
        for r in err_records
    )


async def test_sql_and_duckdb_executors_log_timing_without_raw_rows(tmp_path: Path) -> None:
    from datapilot.core.contracts import ColumnDisplayMeta, DataObjectMeta
    from datapilot.data.adapters.base import (
        CostCheckResult,
        DatasourceConnectionConfig,
        PhysicalTableSchema,
        WarehouseAdapter,
    )
    from datapilot.data.duckdb_executor import DuckDbExecutor
    from datapilot.data.executor import SafeQueryExecutor
    from datapilot.data.guardrails import GuardrailContext
    from datapilot.data.parquet_store import LocalParquetStore
    from datapilot.semantic.assets import ColumnAsset, DomainAsset, TableAsset
    from datapilot.semantic.release import AssetRecord, build_release_package
    from datapilot.semantic.retriever import AccessScope

    configure_logging(
        LoggingConfig(
            env="prod",
            level="INFO",
            log_dir=str(tmp_path),
            console_stream=io.StringIO(),
        )
    )

    class _StubAdapter(WarehouseAdapter):
        engine_type = "mysql"

        def __init__(self) -> None:
            super().__init__(
                DatasourceConnectionConfig(
                    engine="mysql",
                    host="127.0.0.1",
                    port=3306,
                    database_name="bi",
                    username="root",
                    password="",
                )
            )

        def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
            del conn, database

        def _validate_catalog_and_db(
            self,
            database: str | None,
            catalog: str | None,
        ) -> str:
            del catalog
            return database or "bi"

        def _inspect_tables_sync(
            self,
            database: str,
            tables: tuple[str, ...],
            prefixes: tuple[str, ...],
            all_tables: bool,
        ) -> list[PhysicalTableSchema]:
            del database, tables, prefixes, all_tables
            return []

        def _check_cost_sync(self, *_a: Any, **_kw: Any) -> CostCheckResult:
            return CostCheckResult(passed=True, reason=None)

        async def check_cost(self, *_a: Any, **_kw: Any) -> CostCheckResult:
            return CostCheckResult(passed=True, reason=None)

        async def fetch_rows(self, *_a: Any, **_kw: Any) -> list[dict[str, Any]]:
            return [{"customer_name": "TOP_SECRET_CUSTOMER_ROW_999", "spend": 123.45}]

    t_ref = "mysql_main:bi.orders"
    domain = DomainAsset(code="sales", name="销售", table_refs=[t_ref])
    table = TableAsset(
        datasource="mysql_main",
        table_fqn="bi.orders",
        name="订单表",
        category="business",
    )
    cols = [
        ColumnAsset(table_ref=t_ref, column_name="customer_name", name="客户名"),
        ColumnAsset(table_ref=t_ref, column_name="spend", name="消费", additivity="additive"),
    ]
    pkg = build_release_package(
        "sales",
        [AssetRecord(domain), AssetRecord(table), *(AssetRecord(c) for c in cols)],
    )
    ctx = GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(rls_bypass=True),
    )
    executor = SafeQueryExecutor()
    with bound_log_context(request_id="req_sql01"):
        blocked = await executor.execute("DELETE FROM bi.orders", ctx, _StubAdapter())
        assert blocked.status == "blocked"
        ok_res = await executor.execute(
            "SELECT customer_name, spend FROM bi.orders",
            ctx,
            _StubAdapter(),
        )
        assert ok_res.status == "ok"

        # DuckDB execution + blocked query
        pq_store = LocalParquetStore(tmp_path / "pq")
        col_metas = (
            ColumnDisplayMeta(
                key="customer_name",
                display_name="客户名",
                source_kind="column",
                lane="green",
            ),
            ColumnDisplayMeta(
                key="spend",
                display_name="消费",
                source_kind="column",
                lane="green",
                additivity="additive",
                value_type="numeric",
                semantic_role="measure",
            ),
        )
        pq_uri = pq_store.write_rows(
            "sess_d1",
            "obj_1",
            [{"customer_name": "TOP_SECRET_DUCK_ROW_888", "spend": 50.0}],
            col_metas,
        )
        obj_meta = DataObjectMeta(
            obj_id="obj_1",
            sql="SELECT customer_name, spend FROM bi.orders",
            columns=col_metas,
            row_count=1,
            parquet_uri=pq_uri,
            access_scope_hash="scope_h1",
        )
        duck = DuckDbExecutor()
        d_blk = await duck.execute(
            "DROP TABLE obj_1",
            session_id="sess_d1",
            available_objects={"obj_1": obj_meta},
            parquet_store=pq_store,
            current_access_scope_hash="scope_h1",
            current_watermarks={},
            guardrail_context=ctx,
        )
        assert d_blk.status == "blocked"
        d_ok = await duck.execute(
            "SELECT customer_name, SUM(spend) AS total_spend FROM obj_1 GROUP BY customer_name",
            session_id="sess_d1",
            available_objects={"obj_1": obj_meta},
            parquet_store=pq_store,
            current_access_scope_hash="scope_h1",
            current_watermarks={},
            guardrail_context=ctx,
        )
        assert d_ok.status == "ok"

    reset_logging()
    raw_app = (tmp_path / "app.jsonl").read_text(encoding="utf-8")
    assert "TOP_SECRET_CUSTOMER_ROW_999" not in raw_app
    assert "TOP_SECRET_DUCK_ROW_888" not in raw_app
    records = [json.loads(line) for line in raw_app.splitlines() if line.strip()]
    events = {r["event"] for r in records}
    assert {"sql.guardrail.blocked", "sql.executed", "duckdb.blocked", "duckdb.executed"} <= events
    sql_ok = next(r for r in records if r["event"] == "sql.executed")
    assert sql_ok["row_count"] == 1
    assert sql_ok["duration_ms"] >= 0


async def test_patrol_cycle_mints_patrol_request_id_and_logs_summary(tmp_path: Path) -> None:
    from datapilot.api.scheduler import run_patrol_cycle_once

    configure_logging(
        LoggingConfig(
            env="prod",
            level="INFO",
            log_dir=str(tmp_path),
            console_stream=io.StringIO(),
        )
    )

    class _FakeScalarResult:
        def __init__(self, value: Any) -> None:
            self._value = value

        def scalar(self) -> Any:
            return self._value

    class _FakeConn:
        async def execution_options(self, **_kw: Any) -> _FakeConn:
            return self

        async def execute(self, *_a: Any, **_kw: Any) -> _FakeScalarResult:
            return _FakeScalarResult(True)

        async def scalar(self, *_a: Any, **_kw: Any) -> bool:
            return True

        async def invalidate(self) -> None:
            return None

        async def __aenter__(self) -> _FakeConn:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    class _FakeEngine:
        def connect(self) -> _FakeConn:
            return _FakeConn()

    class _FakeWarehouseStore:
        async def patrol_schema_drift(self) -> Any:
            return type(
                "Patrol", (), {"checked_tables": 3, "opened_issues": (), "resolved_count": 1}
            )()

    class _FakeAssetStore:
        async def list_assets(self, **_kw: Any) -> list[Any]:
            return []

    summary = await run_patrol_cycle_once(
        _FakeEngine(),  # type: ignore[arg-type]
        _FakeWarehouseStore(),  # type: ignore[arg-type]
        _FakeAssetStore(),  # type: ignore[arg-type]
    )
    reset_logging()

    assert summary.acquired_lock is True
    records = [
        json.loads(line)
        for line in (tmp_path / "app.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    done = next(r for r in records if r["event"] == "patrol.cycle.done")
    assert str(done["request_id"]).startswith("patrol_")
    assert done["path"] == "scheduler:patrol"
    assert done["checked_tables"] == 3
    assert done["resolved_issues"] == 1
    assert done["duration_ms"] >= 0


def test_query_log_records_and_cli_logs_inspector_across_live_and_gz(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import date

    from datapilot.api import cli as datapilot_cli
    from datapilot.observability import LogQueryFilter, format_log_timeline, query_log_records

    # Seed archived gz logs (old + recent) and active live logs
    with gzip.open(tmp_path / "app.2026-12-20.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2026-12-20T10:00:00+08:00",
                    "level": "info",
                    "event": "old.event",
                    "request_id": "req_old",
                }
            )
            + "\n"
        )
    with gzip.open(tmp_path / "app.2026-12-30.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2026-12-30T23:59:58.100+08:00",
                    "level": "info",
                    "event": "agent.turn.start",
                    "request_id": "req_trace01",
                    "session_id": "sess_99",
                    "path": "/api/v1/agent/ask/stream",
                }
            )
            + "\n"
        )
        fh.write("not-valid-json-line\n")

    (tmp_path / "app.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-31T00:00:02.500+08:00",
                        "level": "info",
                        "event": "sql.executed",
                        "request_id": "req_trace01",
                        "session_id": "sess_99",
                        "duration_ms": 12500.5,
                        "row_count": 42,
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-31T00:00:05.000+08:00",
                        "level": "error",
                        "event": "agent.turn.failed",
                        "request_id": "req_trace01",
                        "session_id": "sess_99",
                        "duration_ms": 15000.0,
                        "exception": (
                            'Traceback (most recent call last):\n  File "a.py", line 1\n'
                            "RuntimeError: boom"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "error.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ts": "2026-12-31T00:00:01+08:00",
                        "level": "warning",
                        "event": "llm.call.retry",
                        "request_id": "req_e1",
                    }
                ),
                json.dumps(
                    {
                        "ts": "2026-12-31T00:00:05+08:00",
                        "level": "error",
                        "event": "agent.turn.failed",
                        "request_id": "req_trace01",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    ref_today = date(2026, 12, 31)
    # 1. Cross-archive chronological request timeline
    trace = query_log_records(
        tmp_path,
        LogQueryFilter(request_id="req_trace01", days=7),
        today=ref_today,
    )
    assert [r["event"] for r in trace] == [
        "agent.turn.start",
        "sql.executed",
        "agent.turn.failed",
    ]
    rendered = format_log_timeline(trace)
    assert "agent.turn.start" in rendered
    assert "RuntimeError: boom" in rendered
    assert "    Traceback (most recent call last):" in rendered

    # 2. Days cutoff skips 2026-12-20 when days=7, includes when days=0
    assert (
        query_log_records(tmp_path, LogQueryFilter(request_id="req_old", days=7), today=ref_today)
        == []
    )
    assert (
        len(
            query_log_records(
                tmp_path,
                LogQueryFilter(request_id="req_old", days=0),
                today=ref_today,
            )
        )
        == 1
    )

    # 3. --errors tail scan & --min-ms threshold via CLI entrypoint
    rc_err = datapilot_cli.main(
        ["logs", "--log-dir", str(tmp_path), "--errors", "--limit", "1", "--json"]
    )
    assert rc_err == 0
    err_out = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(err_out) == 1
    assert err_out[0]["request_id"] == "req_trace01"

    rc_slow = datapilot_cli.main(
        ["logs", "--log-dir", str(tmp_path), "--min-ms", "13000", "--event", "turn", "--days", "0"]
    )
    assert rc_slow == 0
    slow_out = capsys.readouterr().out
    assert "agent.turn.failed" in slow_out
    assert "sql.executed" not in slow_out


def test_cli_ask_json_keeps_stdout_valid_json_while_writing_cli_request_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datapilot.agent.runner import AgentRunResult
    from datapilot.api import cli as datapilot_cli
    from datapilot.observability import get_logger

    monkeypatch.setenv("DATAPILOT_LOG_DIR", str(tmp_path))

    class _FakeServices:
        pass

    class _FakeRunner:
        async def run(self, *_a: Any, **_kw: Any) -> AgentRunResult:
            get_logger("datapilot.test.cli_ask").info("cli.fake_step", duration_ms=15)
            return AgentRunResult(
                answer="ok",
                session_id="sess_cli1",
                events=(),
                data_objects=(),
                materialized_objects=(),
                grounding_passed=True,
                grounding_retries=0,
                grounding_fallback_used=False,
                grounding_ungrounded_numbers=(),
                brake_triggered=None,
                steps=1,
                sql_attempts=0,
                sql_first_pass_ok=None,
                sql_self_healed=False,
                executed_sqls=(),
                tool_trace=(),
                prompt_tokens=10,
                completion_tokens=5,
                total_tokens=15,
                model="fake-model",
            )

    async def _noop_close(_svc: Any) -> None:
        return None

    monkeypatch.setattr(datapilot_cli, "build_services", lambda *_a, **_kw: _FakeServices())
    monkeypatch.setattr(datapilot_cli, "build_agent_runner", lambda _svc: _FakeRunner())
    monkeypatch.setattr(datapilot_cli, "close_services", _noop_close)

    rc = datapilot_cli.main(["ask", "测试提问", "--rls-bypass", "--json"])
    assert rc == 0
    captured = capsys.readouterr()
    # stdout must be 100% pure JSON (console logs routed to stderr)
    parsed = json.loads(captured.out)
    assert parsed["session_id"] == "sess_cli1"
    assert "cli.fake_step" in captured.err

    reset_logging()
    app_lines = [
        json.loads(line)
        for line in (tmp_path / "app.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    step_rec = next(r for r in app_lines if r["event"] == "cli.fake_step")
    assert str(step_rec["request_id"]).startswith("cli_")
    assert step_rec["path"] == "cli:ask"


def test_red_tier_regressions_redaction_corrupt_gz_unwritable_dir_and_debug_clamps(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import date

    from datapilot.observability import LogQueryFilter, query_log_records

    # 1. Redaction covers JSON-quoted keys, prefixed keys, spaces in quotes, headers,
    #    deep nesting (>6), and arbitrary non-string objects (e.g. Exception kwargs).
    deep_nested: dict[str, Any] = {"lvl": 1}
    cursor = deep_nested
    for i in range(2, 9):
        nxt: dict[str, Any] = {"lvl": i}
        cursor["child"] = nxt
        cursor = nxt
    cursor["db_password"] = "deep-secret-pw"

    event: dict[str, Any] = {
        "event": (
            'Payload {"api_key": "custom-raw-key"} '
            "db_password='my space secret' "
            "Authorization: Basic dXNlcjpwYXNz "
            "Cookie: sid=raw_cookie_val"
        ),
        "raw_exc": RuntimeError("DSN postgresql://u:obj_secret_pw@127.0.0.1/db"),
        "deep": deep_nested,
    }
    cleaned = redact_and_truncate_processor(None, "error", event)
    assert "custom-raw-key" not in cleaned["event"]
    assert "my space secret" not in cleaned["event"]
    assert "dXNlcjpwYXNz" not in cleaned["event"]
    assert "raw_cookie_val" not in cleaned["event"]
    assert "obj_secret_pw" not in cleaned["raw_exc"]
    assert "deep-secret-pw" not in json.dumps(cleaned["deep"])

    # 2. Corrupt/truncated .jsonl.gz archive does not crash query_log_records
    (tmp_path / "app.2026-12-30.jsonl.gz").write_bytes(b"\x1f\x8b\x08\x00corrupt-truncated")
    (tmp_path / "app.jsonl").write_text(
        json.dumps(
            {
                "ts": "2026-12-31T01:00:00+08:00",
                "level": "info",
                "event": "still.readable",
                "request_id": "req_ok_after_corrupt",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    recs = query_log_records(
        tmp_path,
        LogQueryFilter(request_id="req_ok_after_corrupt", days=7),
        today=date(2026, 12, 31),
    )
    assert len(recs) == 1
    assert recs[0]["event"] == "still.readable"

    # 3. Unwritable log_dir fails open to console; uvicorn.error inherits DEBUG;
    #    httpcore/httpx stay clamped at WARNING even under DEBUG.
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file blocking mkdir", encoding="utf-8")
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    buf = io.StringIO()
    configure_logging(
        LoggingConfig(
            env="dev",
            level="DEBUG",
            log_dir=str(blocker),
            console_stream=buf,
        )
    )
    err_out = capsys.readouterr().err
    assert "Failed to initialize file log handlers" in err_out
    assert logging.getLogger("uvicorn.error").level == logging.NOTSET
    assert logging.getLogger("httpcore").level == logging.WARNING
    assert logging.getLogger("httpx").level == logging.WARNING
    get_logger("datapilot.test.failopen").debug("console.still.works")
    assert "console.still.works" in buf.getvalue()
    reset_logging()
