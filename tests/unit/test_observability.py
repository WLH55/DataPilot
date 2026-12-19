"""Offline L1 unit tests for src/datapilot/observability/."""

from __future__ import annotations

import ast
import io
import json
import logging
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import FailClosedError
from datapilot.db.tables import audit_traces, sql_audit_logs
from datapilot.observability import (
    ATTR_DATAPILOT_DEPT_ID,
    ATTR_DATAPILOT_ERROR_CODE,
    ATTR_DATAPILOT_MODE,
    ATTR_DATAPILOT_SESSION_ID,
    ATTR_DATAPILOT_TRACE_ID,
    ATTR_DATAPILOT_USER_ID,
    ATTR_GEN_AI_REQUEST_MODEL,
    ATTR_GEN_AI_SYSTEM,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    AuditStore,
    AuditTraceRecord,
    PostgresSpanExporter,
    RecordedSpan,
    SqlAuditRecord,
    bind_trace_context,
    clear_trace_context,
    configure_logging,
    get_logger,
    setup_telemetry,
    trace_span,
)


class _StubMappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def one_or_none(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _StubResult:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self._rows = rows or []

    def mappings(self) -> _StubMappingsResult:
        return _StubMappingsResult(self._rows)


class _StubAsyncConnection:
    def __init__(self, engine: _StubAsyncEngine) -> None:
        self._engine = engine

    async def execute(self, stmt: Any, params: Mapping[str, Any] | None = None) -> _StubResult:
        compiled = stmt.compile(dialect=postgresql.dialect())
        bound = dict(compiled.params)
        if params:
            bound.update(params)
        self._engine.executed.append((str(compiled), bound))
        if self._engine.raise_on_execute is not None:
            raise self._engine.raise_on_execute
        return self._engine.next_results.pop(0) if self._engine.next_results else _StubResult()


class _StubAsyncEngine:
    def __init__(
        self,
        results: list[_StubResult] | None = None,
        *,
        raise_on_execute: BaseException | None = None,
    ) -> None:
        self.next_results = list(results or [])
        self.raise_on_execute = raise_on_execute
        self.executed: list[tuple[str, dict[str, Any]]] = []

    @asynccontextmanager
    async def connect(self) -> Any:
        yield _StubAsyncConnection(self)

    @asynccontextmanager
    async def begin(self) -> Any:
        yield _StubAsyncConnection(self)


class _RecordingCustomExporter(SpanExporter):
    def __init__(self) -> None:
        self.span_names: list[str] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.span_names.extend(span.name for span in spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def test_configure_logging_json_and_trace_context_binding() -> None:
    stream = io.StringIO()
    configure_logging(level="INFO", json_output=True, stream=stream)
    clear_trace_context()
    try:
        bind_trace_context(trace_id="tr-001", session_id="sess-9", user_id="user-42")
        log = get_logger("datapilot.observability.test")
        log.debug("filtered_out")
        log.info("query_executed", row_count=12)
        bind_trace_context(trace_id="tr-002")
        log.warning("partial_context")
        clear_trace_context()
        log.info("after_clear")
    finally:
        clear_trace_context()
    lines = [json.loads(line) for line in stream.getvalue().strip().splitlines()]
    assert len(lines) == 3
    first, second, third = lines
    assert first["event"] == "query_executed"
    assert first["level"] == "info"
    assert first["logger"] == "datapilot.observability.test"
    assert first["trace_id"] == "tr-001"
    assert first["session_id"] == "sess-9"
    assert first["user_id"] == "user-42"
    assert first["row_count"] == 12
    assert datetime.fromisoformat(first["timestamp"]).tzinfo is not None
    assert second["trace_id"] == "tr-002"
    assert "session_id" not in second
    assert "user_id" not in second
    assert "trace_id" not in third
    assert "session_id" not in third
    assert "user_id" not in third


def test_configure_logging_console_and_input_validation() -> None:
    stream = io.StringIO()
    configure_logging(level=logging.DEBUG, json_output=False, stream=stream)
    clear_trace_context()
    try:
        bind_trace_context(trace_id="tr-console")
        get_logger("datapilot.console").debug("console_ready")
    finally:
        clear_trace_context()
    output = stream.getvalue()
    assert "console_ready" in output
    assert "tr-console" in output
    with pytest.raises(ValueError, match="Unknown logging level"):
        configure_logging(level="NON_EXISTENT")
    with pytest.raises(ValueError, match="Invalid logging level"):
        configure_logging(level=True)
    with pytest.raises(ValueError, match="trace_id"):
        bind_trace_context(trace_id="   ")
    with pytest.raises(ValueError, match="Logger name"):
        get_logger("   ")


def test_audit_models_match_db_tables_and_validate_invariants() -> None:
    assert set(AuditTraceRecord.model_fields) == set(audit_traces.c.keys())
    assert set(SqlAuditRecord.model_fields) == set(sql_audit_logs.c.keys())
    naive_start = datetime(2026, 5, 1, 8, 0, 0)
    naive_end = datetime(2026, 5, 1, 8, 0, 2)
    trace_rec = AuditTraceRecord(
        trace_id="tr-100",
        request_text="统计昨日投放消耗",
        total_tokens=150,
        prompt_tokens=100,
        completion_tokens=50,
        latency_ms=42.5,
        started_at=naive_start,
        finished_at=naive_end,
    )
    assert trace_rec.started_at.tzinfo == UTC
    assert trace_rec.finished_at is not None and trace_rec.finished_at.tzinfo == UTC
    with pytest.raises(ValidationError):
        trace_rec.status = "error"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        AuditTraceRecord(trace_id="   ")
    with pytest.raises(ValidationError):
        AuditTraceRecord(trace_id="tr-bad", latency_ms=-1.0)
    with pytest.raises(ValidationError):
        AuditTraceRecord(trace_id="tr-bad", started_at=naive_end, finished_at=naive_start)
    with pytest.raises(ValidationError):
        AuditTraceRecord(trace_id="tr-bad", unexpected_field=1)  # type: ignore[call-arg]
    blocked = SqlAuditRecord(
        trace_id="tr-100",
        dialect="MySQL",
        raw_sql="DELETE FROM dwd_orders",
        rewritten_sql=None,
        decision="BLOCKED",  # type: ignore[arg-type]
        block_gate="readonly",
        block_code="NON_SELECT_STATEMENT",
        error_message="Only SELECT/WITH queries are allowed.",
    )
    assert blocked.dialect == "mysql"
    assert blocked.decision == "blocked"
    assert blocked.rewritten_sql is None
    assert blocked.block_gate == "readonly"
    assert blocked.block_code == "NON_SELECT_STATEMENT"
    assert blocked.created_at.tzinfo == UTC
    with pytest.raises(ValidationError):
        SqlAuditRecord(trace_id="tr-100", raw_sql="DELETE FROM x", decision="blocked")
    with pytest.raises(ValidationError):
        SqlAuditRecord(trace_id="tr-100", raw_sql="   ", decision="allowed")
    with pytest.raises(ValidationError):
        SqlAuditRecord(trace_id="tr-100", raw_sql="SELECT 1", decision="allowed", row_count=-5)


async def test_audit_store_in_memory_upsert_and_sql_log_linkage() -> None:
    store = AuditStore()
    assert await store.get_trace("missing-trace") is None
    assert await store.list_sql_logs("missing-trace") == []
    t0 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    initial = AuditTraceRecord(
        trace_id="tr-mem-1",
        session_id="sess-1",
        user_id="u-1",
        request_text="近7天各渠道付费转化率",
        status="running",
        started_at=t0,
    )
    await store.save_trace(initial)
    updated = initial.model_copy(
        update={
            "status": "ok",
            "total_tokens": 512,
            "prompt_tokens": 400,
            "completion_tokens": 112,
            "latency_ms": 188.4,
            "finished_at": t0 + timedelta(seconds=1),
        }
    )
    await store.save_trace(updated)
    loaded = await store.get_trace("tr-mem-1")
    assert loaded == updated
    blocked_log = SqlAuditRecord(
        id="sql-2",
        trace_id="tr-mem-1",
        session_id="sess-1",
        user_id="u-1",
        datasource_id="ds-mysql",
        dialect="mysql",
        raw_sql="SELECT phone FROM dwd_users",
        rewritten_sql=None,
        accessed_tables=["dwd_users"],
        rls_rewritten=False,
        decision="blocked",
        block_gate="column_security",
        block_code="FORBIDDEN_PII_COLUMN",
        error_message="Column 'phone' is marked PII.",
        created_at=t0 + timedelta(milliseconds=200),
    )
    allowed_log = SqlAuditRecord(
        id="sql-1",
        trace_id="tr-mem-1",
        session_id="sess-1",
        user_id="u-1",
        datasource_id="ds-mysql",
        dialect="mysql",
        raw_sql="SELECT dt, SUM(spend) FROM ads_daily WHERE dt >= '2026-05-25' GROUP BY dt",
        rewritten_sql=(
            "SELECT dt, SUM(spend) FROM (SELECT * FROM ads_daily WHERE dept_id = 'growth') "
            "AS ads_daily WHERE dt >= '2026-05-25' GROUP BY dt"
        ),
        accessed_tables=["ads_daily"],
        rls_rewritten=True,
        decision="allowed",
        row_count=7,
        elapsed_ms=23.5,
        created_at=t0 + timedelta(milliseconds=100),
    )
    other_log = SqlAuditRecord(
        id="sql-other",
        trace_id="tr-mem-other",
        raw_sql="SELECT 1",
        decision="allowed",
    )
    await store.save_sql_log(blocked_log)
    await store.save_sql_log(allowed_log)
    await store.save_sql_log(other_log)
    logs = await store.list_sql_logs("tr-mem-1")
    assert [item.id for item in logs] == ["sql-1", "sql-2"]
    assert logs[0].rls_rewritten is True and logs[0].rewritten_sql is not None
    assert logs[1].decision == "blocked" and logs[1].rewritten_sql is None
    with pytest.raises(ValueError, match="Duplicate sql_audit_logs id"):
        await store.save_sql_log(allowed_log)


async def test_audit_store_sqlalchemy_core_compilation_and_roundtrip() -> None:
    t0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    trace_rec = AuditTraceRecord(
        trace_id="tr-pg-1",
        session_id="sess-pg",
        user_id="u-pg",
        dept_id="dept-ads",
        request_text="查看昨日ROAS",
        mode="deep",
        status="ok",
        total_tokens=900,
        prompt_tokens=700,
        completion_tokens=200,
        latency_ms=320.5,
        spans_json=[{"name": "agent.turn", "span_id": "0000000000000001"}],
        metadata_json={"source": "unit_test"},
        started_at=t0,
        finished_at=t0 + timedelta(seconds=1),
    )
    blocked_rec = SqlAuditRecord(
        id="log-pg-1",
        trace_id="tr-pg-1",
        session_id="sess-pg",
        user_id="u-pg",
        datasource_id="ds-doris",
        dialect="doris",
        raw_sql="SELECT * FROM mysql_catalog.prod.orders",
        rewritten_sql=None,
        accessed_tables=["mysql_catalog.prod.orders"],
        rls_rewritten=False,
        decision="blocked",
        block_gate="catalog_guard",
        block_code="FORBIDDEN_CATALOG",
        error_message="External mysql_catalog queries are blocked.",
        created_at=t0,
    )
    stub = _StubAsyncEngine(
        [
            _StubResult(),
            _StubResult(),
            _StubResult(rows=[trace_rec.model_dump()]),
            _StubResult(rows=[blocked_rec.model_dump()]),
        ]
    )
    store = AuditStore(cast(AsyncEngine, stub))
    await store.save_trace(trace_rec)
    await store.save_sql_log(blocked_rec)
    fetched_trace = await store.get_trace("tr-pg-1")
    fetched_logs = await store.list_sql_logs("tr-pg-1")
    assert fetched_trace == trace_rec
    assert fetched_logs == [blocked_rec]
    assert len(stub.executed) == 4
    insert_trace_sql, insert_trace_params = stub.executed[0]
    assert "INSERT INTO audit_traces" in insert_trace_sql
    assert "ON CONFLICT (trace_id) DO UPDATE" in insert_trace_sql
    assert insert_trace_params["trace_id"] == "tr-pg-1"
    assert insert_trace_params["total_tokens"] == 900
    insert_sql_log, insert_sql_params = stub.executed[1]
    assert "INSERT INTO sql_audit_logs" in insert_sql_log
    assert insert_sql_params["trace_id"] == "tr-pg-1"
    assert insert_sql_params["rewritten_sql"] is None
    assert insert_sql_params["block_gate"] == "catalog_guard"
    assert insert_sql_params["block_code"] == "FORBIDDEN_CATALOG"
    select_trace_sql, select_trace_params = stub.executed[2]
    assert "FROM audit_traces" in select_trace_sql
    assert select_trace_params["trace_id_1"] == "tr-pg-1"
    select_logs_sql, select_logs_params = stub.executed[3]
    assert "FROM sql_audit_logs" in select_logs_sql
    assert "ORDER BY sql_audit_logs.created_at ASC" in select_logs_sql
    assert select_logs_params["trace_id_1"] == "tr-pg-1"


async def test_otel_span_export_links_audit_trace_and_sql_logs_async_safe() -> None:
    store = AuditStore()
    runtime = setup_telemetry(service_name="datapilot-test")
    with trace_span(
        runtime.tracer,
        "agent.request",
        attributes={
            ATTR_DATAPILOT_SESSION_ID: "sess-e2e",
            ATTR_DATAPILOT_USER_ID: "u-e2e",
            ATTR_DATAPILOT_DEPT_ID: "dept-growth",
            ATTR_DATAPILOT_MODE: "deep",
        },
    ) as root_span:
        otel_trace_id = f"{root_span.get_span_context().trace_id:032x}"
        with trace_span(
            runtime.tracer,
            "llm.chat",
            attributes={
                ATTR_GEN_AI_SYSTEM: "openai",
                ATTR_GEN_AI_REQUEST_MODEL: "gpt-4.1",
                ATTR_GEN_AI_USAGE_INPUT_TOKENS: 240,
                ATTR_GEN_AI_USAGE_OUTPUT_TOKENS: 85,
                "datapilot.tables": ["dwd_rev"],
                "datapilot.extra": {"step": 1},
                "datapilot.skipped": None,
            },
        ):
            pass
        with trace_span(runtime.tracer, "sql.execute", attributes={"db.system": "mysql"}):
            await store.save_sql_log(
                SqlAuditRecord(
                    trace_id=otel_trace_id,
                    session_id="sess-e2e",
                    user_id="u-e2e",
                    dialect="mysql",
                    raw_sql=(
                        "SELECT dt, SUM(revenue) FROM dwd_rev WHERE dt='2026-06-01' GROUP BY dt"
                    ),
                    rewritten_sql=(
                        "SELECT dt, SUM(revenue) FROM "
                        "(SELECT * FROM dwd_rev WHERE dept_id='dept-growth') AS dwd_rev "
                        "WHERE dt='2026-06-01' GROUP BY dt"
                    ),
                    accessed_tables=["dwd_rev"],
                    rls_rewritten=True,
                    decision="allowed",
                    row_count=1,
                    elapsed_ms=11.3,
                )
            )
            await store.save_sql_log(
                SqlAuditRecord(
                    trace_id=otel_trace_id,
                    session_id="sess-e2e",
                    user_id="u-e2e",
                    dialect="mysql",
                    raw_sql="SELECT email FROM dwd_rev",
                    rewritten_sql=None,
                    accessed_tables=["dwd_rev"],
                    rls_rewritten=False,
                    decision="blocked",
                    block_gate="column_security",
                    block_code="FORBIDDEN_PII_COLUMN",
                    error_message="PII column blocked.",
                )
            )
    buffered = runtime.exporter.get_finished_spans()
    assert len(buffered) == 3
    by_name = {span.name: span for span in buffered}
    assert by_name["agent.request"].parent_span_id is None
    assert by_name["llm.chat"].parent_span_id == by_name["agent.request"].span_id
    assert by_name["sql.execute"].parent_span_id == by_name["agent.request"].span_id
    assert by_name["llm.chat"].attributes[ATTR_GEN_AI_SYSTEM] == "openai"
    assert by_name["llm.chat"].attributes[ATTR_DATAPILOT_TRACE_ID] == otel_trace_id
    assert all(span.status == "ok" and span.duration_ms >= 0.0 for span in buffered)
    saved_traces = await runtime.exporter.flush_to_store(store)
    assert len(saved_traces) == 1
    assert runtime.exporter.get_finished_spans() == []
    stored_trace = await store.get_trace(otel_trace_id)
    assert stored_trace is not None
    assert stored_trace.session_id == "sess-e2e"
    assert stored_trace.user_id == "u-e2e"
    assert stored_trace.dept_id == "dept-growth"
    assert stored_trace.mode == "deep"
    assert stored_trace.status == "ok"
    assert len(stored_trace.spans_json) == 3
    linked_sql = await store.list_sql_logs(otel_trace_id)
    assert len(linked_sql) == 2
    assert {item.decision for item in linked_sql} == {"allowed", "blocked"}
    blocked_entry = next(item for item in linked_sql if item.decision == "blocked")
    assert blocked_entry.rewritten_sql is None
    assert blocked_entry.block_gate == "column_security"
    assert blocked_entry.block_code == "FORBIDDEN_PII_COLUMN"
    assert runtime.force_flush() is True
    runtime.shutdown()
    assert runtime.force_flush() is False
    assert runtime.exporter.export([]) is SpanExportResult.FAILURE


async def test_custom_datapilot_trace_id_grouping_and_existing_trace_merge() -> None:
    store = AuditStore()
    existing = AuditTraceRecord(
        trace_id="biz-trace-99",
        session_id="sess-biz",
        user_id="u-biz",
        request_text="汇总本月广告ROI",
        total_tokens=450,
        prompt_tokens=300,
        completion_tokens=150,
    )
    await store.save_trace(existing)
    runtime = setup_telemetry(service_name="datapilot-merge")
    with trace_span(
        runtime.tracer,
        "agent.turn",
        attributes={ATTR_DATAPILOT_TRACE_ID: "biz-trace-99"},
    ):
        with trace_span(runtime.tracer, "semantic.retrieve"):
            pass
    with trace_span(
        runtime.tracer,
        "other.turn",
        attributes={ATTR_DATAPILOT_TRACE_ID: "biz-trace-other"},
    ):
        pass
    matched = runtime.exporter.get_finished_spans(trace_id="biz-trace-99")
    assert {span.name for span in matched} == {"agent.turn", "semantic.retrieve"}
    await runtime.exporter.flush_to_store(store, trace_id="biz-trace-99")
    assert await runtime.exporter.flush_to_store(store, trace_id="biz-trace-99") == []
    remaining = runtime.exporter.get_finished_spans()
    assert [span.name for span in remaining] == ["other.turn"]
    merged = await store.get_trace("biz-trace-99")
    assert merged is not None
    assert merged.request_text == "汇总本月广告ROI"
    assert merged.total_tokens == 450
    assert len(merged.spans_json) == 2
    runtime.shutdown()


async def test_trace_span_records_error_status_and_datapilot_error_code() -> None:
    store = AuditStore()
    runtime = setup_telemetry(service_name="datapilot-err")
    with pytest.raises(FailClosedError, match="RLS_DENIED"):
        with trace_span(
            runtime.tracer,
            "sql.guardrail",
            attributes={ATTR_DATAPILOT_TRACE_ID: "tr-err-1"},
        ):
            raise FailClosedError("RLS_DENIED", "Missing row-level filter grant.")
    spans = runtime.exporter.get_finished_spans(trace_id="tr-err-1")
    assert len(spans) == 1
    err_span = spans[0]
    assert err_span.status == "error"
    assert err_span.status_description is not None and "RLS_DENIED" in err_span.status_description
    assert err_span.attributes["error.type"] == "FailClosedError"
    assert err_span.attributes[ATTR_DATAPILOT_ERROR_CODE] == "RLS_DENIED"
    await runtime.exporter.flush_to_store(store)
    trace_rec = await store.get_trace("tr-err-1")
    assert trace_rec is not None
    assert trace_rec.status == "error"
    assert trace_rec.error_code == "RLS_DENIED"
    runtime.shutdown()


async def test_exporter_sink_failure_rollback_and_custom_exporter() -> None:
    seen: list[RecordedSpan] = []
    exporter_ok = PostgresSpanExporter(sink=lambda batch: seen.extend(batch))
    runtime_ok = setup_telemetry(service_name="datapilot-sink", exporter=exporter_ok)
    with trace_span(runtime_ok.tracer, "ok.op"):
        pass
    assert len(seen) == 1 and seen[0].name == "ok.op"
    with pytest.raises(ValueError, match="AuditStore"):
        await exporter_ok.flush_to_store()
    failing_engine = _StubAsyncEngine(raise_on_execute=RuntimeError("pg down"))
    failing_store = AuditStore(cast(AsyncEngine, failing_engine))
    with pytest.raises(RuntimeError, match="pg down"):
        await exporter_ok.flush_to_store(failing_store)
    assert len(exporter_ok.get_finished_spans()) == 1
    exporter_ok.clear()
    assert exporter_ok.get_finished_spans() == []
    runtime_ok.shutdown()

    def _broken_sink(_batch: Sequence[RecordedSpan]) -> None:
        raise RuntimeError("sink boom")

    exporter_bad = PostgresSpanExporter(sink=_broken_sink)
    runtime_bad = setup_telemetry(service_name="datapilot-bad-sink", exporter=exporter_bad)
    with trace_span(runtime_bad.tracer, "failing.sink.op"):
        pass
    assert len(exporter_bad.get_finished_spans()) == 1
    runtime_bad.shutdown()
    custom = _RecordingCustomExporter()
    custom_runtime = setup_telemetry(service_name="custom-svc", exporter=custom)
    with trace_span(custom_runtime.tracer, "custom.op"):
        pass
    assert custom.span_names == ["custom.op"]
    custom_runtime.shutdown()
    with pytest.raises(ValueError, match="service_name"):
        setup_telemetry(service_name="   ")
    with pytest.raises(ValueError, match="Span name"):
        with trace_span(custom_runtime.tracer, "  "):
            pass


def test_observability_package_has_zero_orm_and_zero_asyncpg_imports() -> None:
    obs_root = Path(__file__).resolve().parents[2] / "src" / "datapilot" / "observability"
    py_files = list(obs_root.rglob("*.py"))
    assert py_files
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("sqlalchemy.orm")
                    assert not alias.name.startswith("asyncpg")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("sqlalchemy.orm")
                assert not node.module.startswith("asyncpg")
