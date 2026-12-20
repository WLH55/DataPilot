"""Live E2E integration tests for Layer 3 AgentOrchestrator across PG 17, MySQL, and Doris."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.agent import (
    AgentEvent,
    AgentEventType,
    AgentOrchestrator,
    AgentTurnRequest,
    ToolRuntimeDeps,
)
from datapilot.core.contracts import ChartType
from datapilot.core.security import CredentialCipher, RowFilter, TableGrant, UserContext
from datapilot.data import DataExecutor, DorisAdapter, MySQLAdapter, ParquetStore
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceCreate,
    DatasourceRepository,
    audit_traces,
    data_objects,
    datasources,
    semantic_columns,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    sql_audit_logs,
    value_anchors,
)
from datapilot.llm import ChatCompletionResult, LlmMessage, ModelRole, ToolCallRequest
from datapilot.memory import LineageManager
from datapilot.observability import AuditStore, PostgresSpanExporter, setup_telemetry
from datapilot.semantic import SemanticDrafter, SemanticRetriever, SemanticStore

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WAREHOUSE_ENV_PATH = _REPO_ROOT / "deploy" / "test-warehouse" / ".env"
_DAG_FIXED_OBJ_IDS = ("obj_1", "obj_2", "obj_3", "obj_2_v2", "obj_3_v2")


type ScriptedResponder = (
    ChatCompletionResult | Exception | Callable[[list[dict[str, Any]]], ChatCompletionResult]
)


@dataclass(frozen=True, slots=True)
class RecordedCall:
    role: ModelRole
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    response_format: dict[str, Any] | None


class ScriptedLlmRouter:
    """Deterministic role-aware Fake LLM router (0 API cost) for live E2E integration tests."""

    def __init__(
        self,
        responses_by_role: Mapping[ModelRole, Sequence[ScriptedResponder]] | None = None,
    ) -> None:
        self._by_role: dict[ModelRole, list[ScriptedResponder]] = {
            role: list(items) for role, items in (responses_by_role or {}).items()
        }
        self.calls: list[RecordedCall] = []

    def push(self, role: ModelRole, *items: ScriptedResponder) -> None:
        self._by_role.setdefault(role, []).extend(items)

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
        del temperature, max_tokens
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        self.calls.append(
            RecordedCall(
                role=role,
                messages=normalized,
                tools=[dict(t) for t in tools] if tools is not None else None,
                response_format=dict(response_format) if response_format is not None else None,
            )
        )
        queue = self._by_role.get(role)
        if not queue:
            raise AssertionError(
                f"Unexpected LLM call for role={role.value} (call #{len(self.calls)})"
            )
        nxt = queue.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        if callable(nxt):
            return nxt(normalized)
        return nxt


@dataclass(frozen=True, slots=True)
class CleanupScope:
    engine: AsyncEngine
    ds_doris_id: str
    ds_mysql_id: str
    ds_doris_name: str
    ds_mysql_name: str
    term_name: str
    metric_spend: str
    metric_roas: str
    rule_key: str
    user_id: str
    dept_id: str
    session_ids: list[str]
    trace_ids: list[str]
    obj_ids: list[str]
    drafted_table_ids: list[str]


@dataclass(frozen=True, slots=True)
class LiveE2EContext:
    prefix: str
    ds_doris_id: str
    ds_mysql_id: str
    ds_doris_name: str
    ds_mysql_name: str
    term_name: str
    metric_spend: str
    metric_roas: str
    rule_key: str
    user_id: str
    dept_id: str
    user_context: UserContext
    engine: AsyncEngine
    doris_adapter: DorisAdapter
    mysql_adapter: MySQLAdapter
    store: SemanticStore
    retriever: SemanticRetriever
    lineage_mgr: LineageManager
    audit_store: AuditStore
    session_ids: list[str]
    trace_ids: list[str]
    obj_ids: list[str]
    drafted_table_ids: list[str]


def _load_warehouse_env() -> dict[str, str]:
    values: dict[str, str] = {}
    if _WAREHOUSE_ENV_PATH.is_file():
        for raw_line in _WAREHOUSE_ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            values[key.strip()] = val.strip()
    for key, val in os.environ.items():
        if key.startswith(("TEST_MYSQL_", "TEST_DORIS_")):
            values[key] = val
    return values


def _llm_text(
    role: ModelRole,
    content: str,
    *,
    prompt_tokens: int = 80,
    completion_tokens: int = 32,
) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=role,
        model=f"fake-{role.value}",
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        latency_ms=8.0,
        finish_reason="stop",
    )


def _llm_tools(
    *calls: tuple[str, str, dict[str, Any]],
    content: str = "",
    prompt_tokens: int = 90,
    completion_tokens: int = 24,
) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake-reasoning",
        content=content,
        tool_calls=tuple(
            ToolCallRequest(
                id=call_id,
                name=tool_name,
                arguments_json=json.dumps(args, ensure_ascii=False),
            )
            for call_id, tool_name, args in calls
        ),
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        latency_ms=10.0,
        finish_reason="tool_calls",
    )


def _extract_preview_rows_from_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    obj_id: str,
) -> list[dict[str, str]]:
    """Parse real preview table rows from the matching tool message for 100% grounded prose."""
    for msg in reversed(messages):
        if msg.get("role") != "tool":
            continue
        raw = str(msg.get("content") or "")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, Mapping) or payload.get("obj_id") != obj_id:
            continue
        preview = str(payload.get("preview") or "")
        lines = [line.strip() for line in preview.splitlines() if line.strip()]
        if len(lines) < 3:
            continue
        headers = [col.strip() for col in lines[1].split("|")]
        rows: list[dict[str, str]] = []
        for data_line in lines[2:]:
            if data_line.startswith("..."):
                break
            cells = [cell.strip() for cell in data_line.split("|")]
            if len(cells) == len(headers):
                rows.append(dict(zip(headers, cells, strict=True)))
        return rows
    raise AssertionError(f"Could not find preview rows for obj_id={obj_id!r} in tool messages.")


def _make_deps(
    ctx: LiveE2EContext,
    llm_router: ScriptedLlmRouter,
    parquet_dir: Path,
) -> ToolRuntimeDeps:
    return ToolRuntimeDeps(
        llm_router=llm_router,
        retriever=ctx.retriever,
        data_executor=DataExecutor(ParquetStore(parquet_dir)),
        adapters={
            ctx.ds_doris_id: ctx.doris_adapter,
            ctx.ds_mysql_id: ctx.mysql_adapter,
        },
        semantic_store=ctx.store,
        lineage_manager=ctx.lineage_mgr,
        audit_store=ctx.audit_store,
        default_datasource_id=ctx.ds_doris_id,
    )


async def _cleanup_agent_e2e_rows(scope: CleanupScope) -> None:
    """Delete every PG row created by this test run, including LangGraph checkpoints."""
    async with scope.engine.begin() as conn:
        if scope.trace_ids or scope.session_ids:
            sql_cond = (
                sql_audit_logs.c.trace_id.in_(scope.trace_ids)
                | sql_audit_logs.c.session_id.in_(scope.session_ids)
                if scope.trace_ids and scope.session_ids
                else (
                    sql_audit_logs.c.trace_id.in_(scope.trace_ids)
                    if scope.trace_ids
                    else sql_audit_logs.c.session_id.in_(scope.session_ids)
                )
            )
            await conn.execute(delete(sql_audit_logs).where(sql_cond))

            trace_cond = (
                audit_traces.c.trace_id.in_(scope.trace_ids)
                | audit_traces.c.session_id.in_(scope.session_ids)
                if scope.trace_ids and scope.session_ids
                else (
                    audit_traces.c.trace_id.in_(scope.trace_ids)
                    if scope.trace_ids
                    else audit_traces.c.session_id.in_(scope.session_ids)
                )
            )
            await conn.execute(delete(audit_traces).where(trace_cond))

        all_obj_ids = tuple(dict.fromkeys((*scope.obj_ids, *_DAG_FIXED_OBJ_IDS)))
        obj_cond = (
            data_objects.c.session_id.in_(scope.session_ids)
            | data_objects.c.obj_id.in_(all_obj_ids)
            if scope.session_ids
            else data_objects.c.obj_id.in_(all_obj_ids)
        )
        await conn.execute(delete(data_objects).where(obj_cond))

        await conn.execute(
            delete(semantic_rules).where(semantic_rules.c.rule_key == scope.rule_key)
        )
        await conn.execute(
            delete(semantic_metrics).where(
                semantic_metrics.c.name.in_((scope.metric_spend, scope.metric_roas))
            )
        )
        await conn.execute(delete(semantic_terms).where(semantic_terms.c.name == scope.term_name))

        ds_ids = (scope.ds_doris_id, scope.ds_mysql_id)
        tbl_id_subq = select(semantic_tables.c.id).where(
            semantic_tables.c.datasource_id.in_(ds_ids)
        )
        await conn.execute(delete(value_anchors).where(value_anchors.c.table_id.in_(tbl_id_subq)))
        await conn.execute(
            delete(semantic_columns).where(semantic_columns.c.table_id.in_(tbl_id_subq))
        )
        if scope.drafted_table_ids:
            await conn.execute(
                delete(value_anchors).where(value_anchors.c.table_id.in_(scope.drafted_table_ids))
            )
            await conn.execute(
                delete(semantic_columns).where(
                    semantic_columns.c.table_id.in_(scope.drafted_table_ids)
                )
            )
        await conn.execute(
            delete(semantic_tables).where(semantic_tables.c.datasource_id.in_(ds_ids))
        )
        await conn.execute(
            delete(datasources).where(
                datasources.c.id.in_(ds_ids)
                | datasources.c.name.in_((scope.ds_doris_name, scope.ds_mysql_name))
            )
        )


async def _count_residual_rows(scope: CleanupScope) -> dict[str, int]:
    """Count any remaining test rows across foundation tables."""
    counts: dict[str, int] = {}
    ds_ids = (scope.ds_doris_id, scope.ds_mysql_id)
    all_obj_ids = tuple(dict.fromkeys((*scope.obj_ids, *_DAG_FIXED_OBJ_IDS)))

    async with scope.engine.connect() as conn:
        counts["datasources"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(datasources)
                    .where(datasources.c.id.in_(ds_ids))
                )
            ).scalar_one()
        )
        counts["semantic_tables"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(semantic_tables)
                    .where(semantic_tables.c.datasource_id.in_(ds_ids))
                )
            ).scalar_one()
        )
        if scope.drafted_table_ids:
            counts["semantic_columns"] = int(
                (
                    await conn.execute(
                        select(func.count())
                        .select_from(semantic_columns)
                        .where(semantic_columns.c.table_id.in_(scope.drafted_table_ids))
                    )
                ).scalar_one()
            )
            counts["value_anchors"] = int(
                (
                    await conn.execute(
                        select(func.count())
                        .select_from(value_anchors)
                        .where(value_anchors.c.table_id.in_(scope.drafted_table_ids))
                    )
                ).scalar_one()
            )
        else:
            counts["semantic_columns"] = 0
            counts["value_anchors"] = 0
        counts["semantic_terms"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(semantic_terms)
                    .where(semantic_terms.c.name == scope.term_name)
                )
            ).scalar_one()
        )
        counts["semantic_metrics"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(semantic_metrics)
                    .where(semantic_metrics.c.name.in_((scope.metric_spend, scope.metric_roas)))
                )
            ).scalar_one()
        )
        counts["semantic_rules"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(semantic_rules)
                    .where(semantic_rules.c.rule_key == scope.rule_key)
                )
            ).scalar_one()
        )
        counts["data_objects"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(data_objects)
                    .where(
                        data_objects.c.session_id.in_(scope.session_ids)
                        | data_objects.c.obj_id.in_(all_obj_ids)
                    )
                )
            ).scalar_one()
        )
        counts["audit_traces"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(audit_traces)
                    .where(
                        audit_traces.c.trace_id.in_(scope.trace_ids)
                        | audit_traces.c.session_id.in_(scope.session_ids)
                    )
                )
            ).scalar_one()
        )
        counts["sql_audit_logs"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(sql_audit_logs)
                    .where(
                        sql_audit_logs.c.trace_id.in_(scope.trace_ids)
                        | sql_audit_logs.c.session_id.in_(scope.session_ids)
                    )
                )
            ).scalar_one()
        )
    return counts


async def _scenario_a_fast_flow_guardrail_retry_and_audit(
    ctx: LiveE2EContext,
    tmp_path: Path,
    tracer: Any,
    span_exporter: PostgresSpanExporter,
) -> None:
    """Scenario (a): Fast flow + partition yellow-card retry + RLS + chart + 0-Token + PG audit."""
    session_id = f"{ctx.prefix}_sess_fast"
    trace_id = f"{ctx.prefix}_trace_fast"
    fast_obj_id = f"{ctx.prefix}_fast_daily"
    ctx.session_ids.append(session_id)
    ctx.trace_ids.append(trace_id)
    ctx.obj_ids.append(fast_obj_id)

    def _build_grounded_fast_prose(messages: list[dict[str, Any]]) -> ChatCompletionResult:
        rows = _extract_preview_rows_from_messages(messages, obj_id=fast_obj_id)
        assert len(rows) == 3
        first = rows[0]
        last = rows[-1]
        text_body = (
            f"已基于 Doris 实时投放表完成近3天趋势统计："
            f"{first['stat_date']} 的 total_cost_micros 为 {first['total_cost_micros']}、"
            f"total_clicks 为 {first['total_clicks']}；"
            f"{last['stat_date']} 的 total_cost_micros 为 {last['total_cost_micros']}、"
            f"total_clicks 为 {last['total_clicks']}。"
        )
        return _llm_text(ModelRole.REASONING, text_body)

    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "fast_rc",
                        "retrieve_context",
                        {
                            "query": f"AG_Broad_01 {ctx.metric_spend} cost_micros",
                            "datasource_id": ctx.ds_doris_id,
                        },
                    )
                ),
                # Step 2: Intentionally omit partition predicate on stat_date -> yellow card
                _llm_tools(
                    (
                        "fast_sql_bad",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT stat_date, SUM(cost_micros) AS total_cost_micros, "
                                "SUM(clicks) AS total_clicks "
                                "FROM ads_google_ads_realtime_daily "
                                "GROUP BY stat_date ORDER BY stat_date"
                            ),
                            "datasource_id": ctx.ds_doris_id,
                            "obj_id": fast_obj_id,
                        },
                    )
                ),
                # Step 3: Auto-rewritten SQL with bare-column BETWEEN partition range
                _llm_tools(
                    (
                        "fast_sql_ok",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT stat_date, SUM(cost_micros) AS total_cost_micros, "
                                "SUM(clicks) AS total_clicks "
                                "FROM ads_google_ads_realtime_daily "
                                "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-10' "
                                "GROUP BY stat_date ORDER BY stat_date"
                            ),
                            "datasource_id": ctx.ds_doris_id,
                            "obj_id": fast_obj_id,
                        },
                    )
                ),
                # Step 4: Render pure-data ChartSpec + eligible_chart_types
                _llm_tools(
                    (
                        "fast_chart",
                        "render_report_block",
                        {
                            "obj_id": fast_obj_id,
                            "chart_type": "line",
                            "title": "Daily Cost Micros Trend",
                            "encodings": {"x": "stat_date", "y": ["total_cost_micros"]},
                        },
                    )
                ),
                # Step 5: Grounded prose citing real live Doris numbers
                _build_grounded_fast_prose,
            ]
        }
    )

    deps = _make_deps(ctx, llm, tmp_path / "parquet_fast")
    orch = AgentOrchestrator(deps, tracer=tracer, span_exporter=span_exporter)
    req = AgentTurnRequest(
        session_id=session_id,
        question="查询 AG_Broad_01 cost_micros clicks",
        user_context=ctx.user_context,
    )
    events: list[AgentEvent] = [ev async for ev in orch.run_stream(req, trace_id=trace_id)]
    event_types = [ev.event_type for ev in events]

    sql_indices = [i for i, et in enumerate(event_types) if et is AgentEventType.SQL_EXECUTED]
    assert len(sql_indices) == 2
    chart_idx = event_types.index(AgentEventType.CHART_BLOCK)
    final_idx = event_types.index(AgentEventType.FINAL_REPORT)
    assert sql_indices[0] < sql_indices[1] < chart_idx < final_idx
    assert final_idx == len(events) - 1

    # Verify blocked yellow-card SQL event and RLS-rewritten allowed SQL event.
    blocked_sql_ev = events[sql_indices[0]].payload
    allowed_sql_ev = events[sql_indices[1]].payload
    assert blocked_sql_ev["decision"] == "blocked_recoverable"
    assert blocked_sql_ev["error_code"] == "MISSING_PARTITION_FILTER"
    assert blocked_sql_ev["executed_sql"] is None
    assert allowed_sql_ev["decision"] == "allowed"
    assert allowed_sql_ev["engine"] == "doris"
    assert allowed_sql_ev["rls_applied"] is True
    assert allowed_sql_ev["obj_id"] == fast_obj_id
    assert allowed_sql_ev["row_count"] == 3
    assert "project_id = 5" in str(allowed_sql_ev["executed_sql"]).lower()

    # Verify ChartSpec + eligible_chart_types for 0ms UI switching.
    chart_payload = events[chart_idx].payload
    assert chart_payload["spec"]["chart_type"] == ChartType.LINE.value
    assert ChartType.LINE.value in chart_payload["eligible_chart_types"]
    assert ChartType.BAR.value in chart_payload["eligible_chart_types"]
    assert ChartType.TABLE.value in chart_payload["eligible_chart_types"]

    assert events[final_idx].payload["grounding_passed"] is True
    assert events[final_idx].payload["status"] == "ok"

    # Verify live PG 17 persistence for audit_traces AND both sql_audit_logs (blocked + allowed).
    persisted_trace = await ctx.audit_store.get_trace(trace_id)
    assert persisted_trace is not None
    assert persisted_trace.trace_id == trace_id
    assert persisted_trace.session_id == session_id
    assert persisted_trace.mode == "standard"
    assert persisted_trace.status == "ok"
    assert persisted_trace.total_tokens > 0
    assert persisted_trace.metadata_json["grounding_passed"] is True
    span_names = {str(s.get("name")) for s in persisted_trace.spans_json}
    assert "agent.turn" in span_names
    assert "llm.chat" in span_names
    assert "tool.run_warehouse_sql" in span_names
    assert all(isinstance(s.get("duration_ms"), (int, float)) for s in persisted_trace.spans_json)

    persisted_sql_logs = await ctx.audit_store.list_sql_logs(trace_id)
    assert len(persisted_sql_logs) == 2
    assert all(row.trace_id == trace_id for row in persisted_sql_logs)
    blocked_log = next(row for row in persisted_sql_logs if row.decision == "blocked")
    allowed_log = next(row for row in persisted_sql_logs if row.decision == "allowed")
    assert blocked_log.block_gate == "recoverable"
    assert blocked_log.block_code == "MISSING_PARTITION_FILTER"
    assert blocked_log.rewritten_sql is None
    assert allowed_log.rls_rewritten is True
    assert allowed_log.rewritten_sql is not None
    assert "project_id = 5" in allowed_log.rewritten_sql.lower()
    assert allowed_log.row_count == 3


async def test_agent_orchestrator_live_e2e_pg17_mysql_doris(tmp_path: Path) -> None:
    """Run all five live E2E scenarios against PG 17 + MySQL + Doris with 0 residual PG rows."""
    env = _load_warehouse_env()
    mysql_password = env.get("TEST_MYSQL_PASSWORD")
    if not mysql_password:
        pytest.skip(
            "TEST_MYSQL_PASSWORD not configured in environment or deploy/test-warehouse/.env"
        )
    doris_password = env.get("TEST_DORIS_PASSWORD", "")

    run_suffix = uuid.uuid4().hex[:8]
    prefix = f"agent_e2e_{run_suffix}"
    db_settings = DatabaseSettings()
    pool = DatabasePool(db_settings)
    assert await pool.ping() is True

    cipher = CredentialCipher([Fernet.generate_key()])
    telemetry = setup_telemetry(f"datapilot-{prefix}", exporter=PostgresSpanExporter())

    ds_doris_id = f"{prefix}_ds_doris"
    ds_mysql_id = f"{prefix}_ds_mysql"
    ds_doris_name = f"{prefix}_live_doris"
    ds_mysql_name = f"{prefix}_live_mysql"
    term_name = f"{prefix}_cost_term"
    metric_spend = f"{prefix}_ad_spend_micros"
    metric_roas = f"{prefix}_roas"
    rule_key = f"{prefix}_micros_rule"
    user_id = f"{prefix}_user"
    dept_id = f"{prefix}_dept"

    ds_repo = DatasourceRepository(pool.engine, cipher)
    store = SemanticStore(pool.engine)
    retriever = SemanticRetriever(pool.engine, embedder=None)
    lineage_mgr = LineageManager(pool.engine)
    audit_store = AuditStore(pool.engine)

    session_ids: list[str] = []
    trace_ids: list[str] = []
    obj_ids: list[str] = []
    drafted_table_ids: list[str] = []
    cleanup_scope = CleanupScope(
        engine=pool.engine,
        ds_doris_id=ds_doris_id,
        ds_mysql_id=ds_mysql_id,
        ds_doris_name=ds_doris_name,
        ds_mysql_name=ds_mysql_name,
        term_name=term_name,
        metric_spend=metric_spend,
        metric_roas=metric_roas,
        rule_key=rule_key,
        user_id=user_id,
        dept_id=dept_id,
        session_ids=session_ids,
        trace_ids=trace_ids,
        obj_ids=obj_ids,
        drafted_table_ids=drafted_table_ids,
    )
    test_succeeded = False
    try:
        # Remove any stale fixed DAG object IDs from interrupted runs before starting.
        async with pool.engine.begin() as conn:
            await conn.execute(
                delete(data_objects).where(data_objects.c.obj_id.in_(_DAG_FIXED_OBJ_IDS))
            )

        # 1. Save encrypted datasources and connect live Doris + MySQL adapters.
        await ds_repo.save(
            DatasourceCreate(
                id=ds_doris_id,
                name=ds_doris_name,
                dialect="doris",
                host=env.get("TEST_DORIS_HOST", "127.0.0.1"),
                port=int(env.get("TEST_DORIS_PORT", "19030")),
                username=env.get("TEST_DORIS_USER", "root"),
                password=SecretStr(doris_password),
                database=env.get("TEST_DORIS_DB", "tianji_bi"),
                query_timeout_sec=20,
            )
        )
        await ds_repo.save(
            DatasourceCreate(
                id=ds_mysql_id,
                name=ds_mysql_name,
                dialect="mysql",
                host=env.get("TEST_MYSQL_HOST", "127.0.0.1"),
                port=int(env.get("TEST_MYSQL_PORT", "13306")),
                username=env.get("TEST_MYSQL_USER", "root"),
                password=SecretStr(mysql_password),
                database=env.get("TEST_MYSQL_DB", "tianji_bi"),
                query_timeout_sec=15,
            )
        )
        doris_adapter = DorisAdapter(await ds_repo.get_connection_config(ds_doris_id), cipher)
        mysql_adapter = MySQLAdapter(await ds_repo.get_connection_config(ds_mysql_id), cipher)
        assert await doris_adapter.ping() is True
        assert await mysql_adapter.ping() is True

        # 2. Live generic DDL drafting (4 Doris tables + 26 MySQL tables) into PG 17.
        doris_draft = await SemanticDrafter(doris_adapter, datasource_id=ds_doris_id).draft_tables()
        mysql_draft = await SemanticDrafter(mysql_adapter, datasource_id=ds_mysql_id).draft_tables()
        assert doris_draft.errors == ()
        assert mysql_draft.errors == ()
        assert len(doris_draft.tables) == 4
        assert len(mysql_draft.tables) == 26
        await store.upsert_draft_result(doris_draft)
        await store.upsert_draft_result(mysql_draft)
        async with pool.engine.connect() as conn:
            id_rows = (
                await conn.execute(
                    select(semantic_tables.c.id).where(
                        semantic_tables.c.datasource_id.in_((ds_doris_id, ds_mysql_id))
                    )
                )
            ).all()
        drafted_table_ids.extend(str(row[0]) for row in id_rows)
        assert len(drafted_table_ids) == 30

        # Configure partition_column='stat_date' on drafted realtime ads table for partition gate.
        async with pool.engine.begin() as conn:
            await conn.execute(
                update(semantic_tables)
                .where(
                    (semantic_tables.c.datasource_id == ds_doris_id)
                    & (semantic_tables.c.table_fqn == "ads_google_ads_realtime_daily")
                )
                .values(
                    partition_column="stat_date",
                    partition_format="date",
                    max_partition_span_days=90,
                )
            )
            rt_table_id = (
                await conn.execute(
                    select(semantic_tables.c.id).where(
                        (semantic_tables.c.datasource_id == ds_doris_id)
                        & (semantic_tables.c.table_fqn == "ads_google_ads_realtime_daily")
                    )
                )
            ).scalar_one()
            await conn.execute(
                update(semantic_columns)
                .where(
                    (semantic_columns.c.table_id == rt_table_id)
                    & (semantic_columns.c.column_name == "stat_date")
                )
                .values(is_partition_key=True)
            )

        # 3. Import synthetic governed metrics, rule, term, and overlapping event into PG 17.
        synthetic_yaml = f"""
semantic_version: v1
terms:
  - name: {term_name}
    display_name: Synthetic Cost Micros
    description: Synthetic glossary entry bound to drafted realtime ads table.
    synonyms: [ad_cost_micros]
    related_tables: [ads_google_ads_realtime_daily]
    related_columns: [cost_micros]
    status: certified
metrics:
  - name: {metric_spend}
    display_name: Synthetic Ad Spend Micros
    description: Additive sum of raw micros cost for live Agent E2E verification.
    synonyms: [synthetic_spend, cost_micros]
    expression: cost_micros
    additivity: additive
    unit: micros
    routes:
      - table_fqn: ads_google_ads_realtime_daily
        priority: 1
        expression: cost_micros
        grain: [stat_date, project_id, ad_network_type]
    status: draft
  - name: {metric_roas}
    display_name: ROAS
    description: Certified non-additive return on ad spend metric.
    synonyms: [roas, 广告回报率]
    expression: SUM(all_conversions_value) / NULLIF(SUM(cost_micros) / 1000000.0, 0)
    additivity: non_additive
    routes:
      - table_fqn: ads_google_ads_realtime_daily
        priority: 1
        expression: SUM(all_conversions_value) / NULLIF(SUM(cost_micros) / 1000000.0, 0)
        grain: [stat_date, project_id]
    status: draft
rules:
  - rule_key: {rule_key}
    name: Micros 换算与归因延迟规则
    description: Divide raw micros by 1,000,000 and note attribution maturity delay.
    rule_type: calculation
    rule_body: cost_micros 需除以 1000000 换算为原币金额；近期数据存在归因延迟，报告须提示。
    applies_to_tables: [ads_google_ads_realtime_daily]
    applies_to_metrics: [{metric_spend}, {metric_roas}]
    severity: warning
    status: active
"""
        imported = await store.import_yaml(synthetic_yaml)
        assert imported["metrics"] == 2
        assert imported["rules"] == 1
        assert imported["terms"] == 1
        assert await store.certify_metric(metric_spend) is True
        assert await store.certify_metric(metric_roas) is True

        # Extract real drafted PII columns on MySQL projects table.
        exported_mysql = await store.export_bundle(datasource_id=ds_mysql_id)
        mysql_projects = next(t for t in exported_mysql.tables if t.table_fqn == "projects")
        drafted_project_pii = frozenset(
            col.column_name for col in mysql_projects.columns if col.is_pii
        )
        assert "ads_secret_file_name" in drafted_project_pii

        user_context = UserContext(
            user_id=user_id,
            dept_id=dept_id,
            roles=frozenset({"analyst"}),
            table_grants={
                "ads_google_ads_realtime_daily": TableGrant(
                    allowed_columns=frozenset(
                        {
                            "stat_date",
                            "project_id",
                            "ad_network_type",
                            "ad_group_name",
                            "cost_micros",
                            "clicks",
                            "impressions",
                            "conversions",
                            "all_conversions_value",
                        }
                    ),
                    row_filters=(RowFilter(column="project_id", op="eq", values=(5,)),),
                ),
                "projects": TableGrant(
                    allowed_columns=frozenset({"id", "property_name", "platform"}),
                    pii_columns=drafted_project_pii,
                ),
            },
        )

        ctx = LiveE2EContext(
            prefix=prefix,
            ds_doris_id=ds_doris_id,
            ds_mysql_id=ds_mysql_id,
            ds_doris_name=ds_doris_name,
            ds_mysql_name=ds_mysql_name,
            term_name=term_name,
            metric_spend=metric_spend,
            metric_roas=metric_roas,
            rule_key=rule_key,
            user_id=user_id,
            dept_id=dept_id,
            user_context=user_context,
            engine=pool.engine,
            doris_adapter=doris_adapter,
            mysql_adapter=mysql_adapter,
            store=store,
            retriever=retriever,
            lineage_mgr=lineage_mgr,
            audit_store=audit_store,
            session_ids=session_ids,
            trace_ids=trace_ids,
            obj_ids=obj_ids,
            drafted_table_ids=drafted_table_ids,
        )

        # 4. Run core Q&A scenario against live PG 17, MySQL, and Doris and verify spans_json.
        await _scenario_a_fast_flow_guardrail_retry_and_audit(
            ctx, tmp_path, telemetry.tracer, telemetry.exporter
        )
        test_succeeded = True
    finally:
        telemetry.shutdown()
        await _cleanup_agent_e2e_rows(cleanup_scope)
        residual = await _count_residual_rows(cleanup_scope)
        await pool.dispose()
        if test_succeeded:
            assert all(count == 0 for count in residual.values()), (
                f"Residual PG test rows remained after teardown: {residual}"
            )
