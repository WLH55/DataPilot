"""Offline unit tests for registry-based AgentToolExecutor and its 4 default tools."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from datapilot.agent import (
    DEFAULT_ATOMIC_TOOLS,
    AgentToolExecutor,
    ProtectedWorkingMemory,
    ToolExecutionContext,
    ToolExecutionOutcome,
    ToolRuntimeDeps,
    build_openai_tool_schemas,
)
from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult
from datapilot.data.executor import DataExecutor
from datapilot.data.guardrails.models import TableGuardrailSpec
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage
from datapilot.memory.lineage import LineageManager
from datapilot.observability.audit import AuditStore
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    MetricRoute,
    RetrievedContext,
    SemanticBundle,
    SemanticMetric,
    TableCatalogEntry,
    ValueAnchor,
)


class _DummyLlm:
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
        del role, messages, tools, response_format, temperature, max_tokens
        raise AssertionError("Dummy LLM should not be called by tool executor tests.")


class _FakeAdapter:
    def __init__(self, rows: list[dict[str, Any]] | None = None, dialect: str = "mysql") -> None:
        self._rows = rows or [
            {"stat_date": "2026-12-01", "country_code": "US", "spend": 100.0},
            {"stat_date": "2026-12-02", "country_code": "US", "spend": 200.0},
        ]
        self._dialect = dialect
        self.executed_sqls: list[str] = []

    @property
    def dialect(self) -> str:
        return self._dialect

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        del sql
        return CostCheckResult(allowed=True, dialect=self._dialect, summary="ok")

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        self.executed_sqls.append(sql)
        cols = tuple(self._rows[0].keys()) if self._rows else ()
        return RawQueryResult(
            columns=cols,
            rows=list(self._rows[:max_rows]),
            truncated=False,
            elapsed_ms=2.5,
        )

    async def show_create_table(self, table_fqn: str) -> str:
        return f"CREATE TABLE {table_fqn} (stat_date DATE)"


class _FakeRetriever:
    def __init__(self, ctx: RetrievedContext) -> None:
        self._ctx = ctx

    async def retrieve_context(self, question: str, **_kwargs: Any) -> RetrievedContext:
        del question
        return self._ctx


class _FakeSemanticStore:
    def __init__(self, bundle: SemanticBundle) -> None:
        self._bundle = bundle

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle:
        del datasource_id
        return self._bundle


def _ads_table(fqn: str = "analytics.ads_daily") -> TableCatalogEntry:
    return TableCatalogEntry(
        id="t1",
        datasource_id="default",
        dialect="mysql",
        table_fqn=fqn,
        display_name="Ads Daily",
        table_role="fact",
        primary_key=("stat_date", "country_code"),
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=90,
        time_columns=("stat_date",),
        status="certified",
        columns=(
            ColumnCatalogEntry(
                column_name="stat_date",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
            ),
            ColumnCatalogEntry(
                column_name="country_code",
                data_type="varchar(8)",
                logical_type=LogicalDataType.DIMENSION,
            ),
            ColumnCatalogEntry(
                column_name="spend",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
            ColumnCatalogEntry(
                column_name="roas",
                data_type="double",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.NON_ADDITIVE,
            ),
        ),
    )


def _user_ctx(allowed_tables: Sequence[str] = ("analytics.ads_daily",)) -> UserContext:
    grants = {
        fqn: TableGrant(
            allowed_columns=frozenset({"stat_date", "country_code", "spend", "roas"}),
            pii_columns=frozenset({"user_email"}),
            row_filters=(RowFilter(column="country_code", op="eq", values=("US",)),),
        )
        for fqn in allowed_tables
    }
    return UserContext(
        user_id="u1", dept_id="growth", roles=frozenset({"analyst"}), table_grants=grants
    )


def _make_executor(
    tmp_path: Path,
    *,
    ctx: RetrievedContext | None = None,
    bundle: SemanticBundle | None = None,
    adapter: _FakeAdapter | None = None,
) -> tuple[AgentToolExecutor, _FakeAdapter, AuditStore, LineageManager]:
    pq = ParquetStore(tmp_path / "pq")
    audit = AuditStore()
    lineage = LineageManager()
    adp = adapter or _FakeAdapter()
    deps = ToolRuntimeDeps(
        llm_router=_DummyLlm(),
        retriever=_FakeRetriever(ctx or RetrievedContext()),
        data_executor=DataExecutor(pq),
        adapters={"default": adp},
        semantic_store=_FakeSemanticStore(bundle or SemanticBundle()),
        lineage_manager=lineage,
        audit_store=audit,
    )
    return AgentToolExecutor(deps), adp, audit, lineage


def test_default_tools_and_openai_schemas() -> None:
    assert DEFAULT_ATOMIC_TOOLS == (
        "retrieve_context",
        "run_warehouse_sql",
        "run_duckdb_sql",
        "render_report_block",
    )
    schemas = build_openai_tool_schemas()
    assert [s["function"]["name"] for s in schemas] == list(DEFAULT_ATOMIC_TOOLS)
    with pytest.raises(ValueError, match="Unknown atomic tool"):
        build_openai_tool_schemas(("load_skill",))


async def test_registry_supports_custom_tool_extension(tmp_path: Path) -> None:
    class EchoArgs(BaseModel):
        model_config = ConfigDict(frozen=True, extra="forbid")
        text: str

    async def _echo_handler(args: EchoArgs, ctx: ToolExecutionContext) -> ToolExecutionOutcome:
        return ToolExecutionOutcome(
            tool_name="echo",
            content=json.dumps({"echo": args.text, "user": ctx.user_context.user_id}),
            working_memory=ctx.working_memory,
        )

    executor, _, _, _ = _make_executor(tmp_path)
    executor.register("echo", description="Echo text.", arg_model=EchoArgs, handler=_echo_handler)
    assert "echo" in executor.tool_names()
    assert "echo" in [s["function"]["name"] for s in executor.build_openai_tool_schemas()]

    outcome = await executor.execute_tool(
        tool_name="echo",
        arguments={"text": "hello"},
        user_context=_user_ctx(),
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=ProtectedWorkingMemory(),
    )
    assert outcome.ok
    assert json.loads(outcome.content) == {"echo": "hello", "user": "u1"}


async def test_unknown_tool_and_invalid_args_return_invalid_args(tmp_path: Path) -> None:
    executor, _, _, _ = _make_executor(tmp_path)
    wm = ProtectedWorkingMemory()
    u = _user_ctx()

    for removed in ("load_skill", "ask_user", "propose_memory"):
        res = await executor.execute_tool(
            tool_name=removed,
            arguments={},
            user_context=u,
            session_id="s1",
            trace_id="t1",
            step_index=1,
            working_memory=wm,
        )
        assert res.error_kind == "invalid_args"
        assert res.error_code == "UNKNOWN_TOOL"

    bad_json = await executor.execute_tool(
        tool_name="retrieve_context",
        arguments="{not-json",
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=wm,
    )
    assert bad_json.error_kind == "invalid_args"
    assert bad_json.error_code == "INVALID_TOOL_ARGUMENTS"


async def test_retrieve_context_filters_unauthorized_and_adds_empty_notice(tmp_path: Path) -> None:
    tbl_ok = _ads_table("analytics.ads_daily")
    tbl_secret = _ads_table("analytics.secret_finance")
    ctx = RetrievedContext(
        tables=(tbl_ok, tbl_secret),
        table_specs={
            tbl_ok.table_fqn: tbl_ok.to_guardrail_spec(),
            tbl_secret.table_fqn: tbl_secret.to_guardrail_spec(),
        },
        value_anchors=(
            ValueAnchor(table_fqn=tbl_ok.table_fqn, column_name="country_code", raw_value="US"),
            ValueAnchor(table_fqn=tbl_secret.table_fqn, column_name="country_code", raw_value="CN"),
        ),
        catalog_directory=(
            f"{tbl_ok.table_fqn}: Ads",
            f"{tbl_secret.table_fqn}: Secret",
        ),
    )
    executor, _, _, _ = _make_executor(tmp_path, ctx=ctx)

    partial = await executor.execute_tool(
        tool_name="retrieve_context",
        arguments={"query": "ads"},
        user_context=_user_ctx((tbl_ok.table_fqn,)),
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=ProtectedWorkingMemory(),
    )
    assert partial.ok
    body = json.loads(partial.content)
    assert [t["table_fqn"] for t in body["tables"]] == [tbl_ok.table_fqn]
    assert [t["datasource_id"] for t in body["tables"]] == [tbl_ok.datasource_id]
    assert [a["table_fqn"] for a in body["value_anchors"]] == [tbl_ok.table_fqn]
    assert len(body["catalog_directory"]) == 1
    assert "notice" not in body

    empty = await executor.execute_tool(
        tool_name="retrieve_context",
        arguments={"query": "secret"},
        user_context=_user_ctx(("analytics.other_table",)),
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=ProtectedWorkingMemory(),
    )
    assert empty.ok
    empty_body = json.loads(empty.content)
    assert empty_body["tables"] == []
    assert "notice" in empty_body


async def test_warehouse_sql_hydrates_missing_specs_records_object_and_blocks_pii(
    tmp_path: Path,
) -> None:
    tbl = _ads_table()
    metric = SemanticMetric(
        name="total_spend",
        display_name="Total Spend",
        expression="spend",
        additivity=Additivity.ADDITIVE,
        routes=(MetricRoute(table_fqn=tbl.table_fqn, priority=1),),
    )
    bundle = SemanticBundle(tables=(tbl,), metrics=(metric,))
    executor, adapter, audit, lineage = _make_executor(tmp_path, bundle=bundle)
    wm = ProtectedWorkingMemory(visible_tables=(tbl.table_fqn,))
    u = _user_ctx()

    # Valid query hydrates missing TableGuardrailSpec from SemanticStore and applies RLS.
    ok_res = await executor.execute_tool(
        tool_name="run_warehouse_sql",
        arguments={
            "sql": (
                f"SELECT stat_date, SUM(spend) AS spend FROM {tbl.table_fqn} "
                "WHERE stat_date BETWEEN '2026-12-01' AND '2026-12-02' GROUP BY stat_date"
            )
        },
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=wm,
    )
    assert ok_res.ok
    assert len(adapter.executed_sqls) == 1
    assert "US" in adapter.executed_sqls[0]
    assert len(ok_res.working_memory.data_objects) == 1
    obj_id = ok_res.working_memory.data_objects[0].obj_id
    recorded = await lineage.list_session_objects("s1")
    assert any(rec.meta.obj_id == obj_id for rec in recorded)

    # DuckDB secondary query works directly on recorded object without staleness checks.
    duck_res = await executor.execute_tool(
        tool_name="run_duckdb_sql",
        arguments={
            "sql": f"SELECT SUM(spend) AS total_spend FROM {obj_id}",
            "input_obj_ids": [obj_id],
        },
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=2,
        working_memory=ok_res.working_memory,
    )
    assert duck_res.ok
    assert duck_res.sql_event is not None and duck_res.sql_event.engine == "duckdb"

    # Chart block validates ChartSpec and rejects unknown obj_id cleanly.
    chart_ok = await executor.execute_tool(
        tool_name="render_report_block",
        arguments={
            "obj_id": obj_id,
            "chart_type": "line",
            "title": "Spend Trend",
            "encodings": {"x": "stat_date", "y": ["spend"]},
        },
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=3,
        working_memory=duck_res.working_memory,
    )
    assert chart_ok.ok and chart_ok.chart_block is not None
    assert chart_ok.chart_block.spec.template_id is None

    chart_missing = await executor.execute_tool(
        tool_name="render_report_block",
        arguments={
            "obj_id": "obj_missing",
            "chart_type": "line",
            "title": "Missing",
            "encodings": {"x": "stat_date", "y": ["spend"]},
        },
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=4,
        working_memory=duck_res.working_memory,
    )
    assert chart_missing.error_code == "UNKNOWN_DATA_OBJECT"

    # PII column is blocked Fail-Closed and recorded in audit log.
    pii_res = await executor.execute_tool(
        tool_name="run_warehouse_sql",
        arguments={"sql": f"SELECT user_email FROM {tbl.table_fqn} WHERE stat_date = '2026-12-01'"},
        user_context=u,
        session_id="s1",
        trace_id="t1",
        step_index=5,
        working_memory=ok_res.working_memory,
    )
    assert pii_res.error_kind == "fail_closed"
    logs = await audit.list_sql_logs("t1")
    assert [log.decision for log in logs] == ["allowed", "allowed", "blocked"]


async def test_warehouse_sql_missing_datasource_returns_recoverable(tmp_path: Path) -> None:
    spec = TableGuardrailSpec(
        table_fqn="analytics.ads_daily",
        table_role="fact",
        partition_column="stat_date",
        partition_format="date",
    )
    executor, _, _, _ = _make_executor(tmp_path)
    res = await executor.execute_tool(
        tool_name="run_warehouse_sql",
        arguments={
            "sql": "SELECT stat_date FROM analytics.ads_daily WHERE stat_date = '2026-12-01'",
            "datasource_id": "no_such_ds",
        },
        user_context=_user_ctx(),
        session_id="s1",
        trace_id="t1",
        step_index=1,
        working_memory=ProtectedWorkingMemory(table_specs={"analytics.ads_daily": spec}),
    )
    assert res.error_kind == "recoverable"
    assert res.error_code == "UNKNOWN_DATASOURCE"
