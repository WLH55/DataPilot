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
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.agent import (
    INTERRUPTED_TOOL_CODE,
    AgentEvent,
    AgentEventType,
    AgentOrchestrator,
    AgentTurnRequest,
    ContextCompactor,
    OutlineDecision,
    PromptComposer,
    ProtectedWorkingMemory,
    ToolRuntimeDeps,
    validate_preference_proposal,
)
from datapilot.agent.tools import ALL_ATOMIC_TOOLS
from datapilot.core.contracts import ChartType
from datapilot.core.errors import FailClosedError
from datapilot.core.policy import FAST_POLICY
from datapilot.core.security import CredentialCipher, RowFilter, TableGrant, UserContext
from datapilot.data import DataExecutor, DorisAdapter, MySQLAdapter, ParquetStore
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    DatasourceCreate,
    DatasourceRepository,
    PostgresCheckpointerManager,
    audit_traces,
    data_objects,
    datasources,
    semantic_columns,
    semantic_events,
    semantic_metrics,
    semantic_rules,
    semantic_tables,
    semantic_terms,
    skills,
    sql_audit_logs,
    user_preferences,
    value_anchors,
)
from datapilot.llm import ChatCompletionResult, LlmMessage, ModelRole, TokenCounter, ToolCallRequest
from datapilot.memory import LineageManager, LineageStatus, PreferenceManager, PreferenceStatus
from datapilot.observability import AuditStore, PostgresSpanExporter, setup_telemetry
from datapilot.semantic import SemanticDrafter, SemanticRetriever, SemanticStore, SkillRegistry

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WAREHOUSE_ENV_PATH = _REPO_ROOT / "deploy" / "test-warehouse" / ".env"
_SKILLS_ROOT = _REPO_ROOT / "skills"
_CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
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
    event_key: str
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
    event_key: str
    user_id: str
    dept_id: str
    user_context: UserContext
    engine: AsyncEngine
    doris_adapter: DorisAdapter
    mysql_adapter: MySQLAdapter
    store: SemanticStore
    retriever: SemanticRetriever
    registry: SkillRegistry
    lineage_mgr: LineageManager
    pref_mgr: PreferenceManager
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
        skill_registry=ctx.registry,
        lineage_manager=ctx.lineage_mgr,
        preference_manager=ctx.pref_mgr,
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

        owners = (scope.user_id, scope.dept_id)
        await conn.execute(delete(user_preferences).where(user_preferences.c.owner_id.in_(owners)))
        await conn.execute(delete(skills).where(skills.c.owner_id.in_(owners)))

        await conn.execute(
            delete(semantic_events).where(semantic_events.c.event_key == scope.event_key)
        )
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

        if scope.session_ids:
            for ckpt_table in _CHECKPOINT_TABLES:
                exists = (
                    await conn.execute(
                        text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{ckpt_table}"}
                    )
                ).scalar_one_or_none()
                if exists is not None:
                    await conn.execute(
                        text(f"DELETE FROM {ckpt_table} WHERE thread_id = ANY(:tids)"),
                        {"tids": list(scope.session_ids)},
                    )


async def _count_residual_rows(scope: CleanupScope) -> dict[str, int]:
    """Count any remaining test rows across foundation + LangGraph checkpoint tables."""
    counts: dict[str, int] = {}
    ds_ids = (scope.ds_doris_id, scope.ds_mysql_id)
    owners = (scope.user_id, scope.dept_id)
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
        counts["semantic_events"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(semantic_events)
                    .where(semantic_events.c.event_key == scope.event_key)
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
        counts["user_preferences"] = int(
            (
                await conn.execute(
                    select(func.count())
                    .select_from(user_preferences)
                    .where(user_preferences.c.owner_id.in_(owners))
                )
            ).scalar_one()
        )
        counts["skills"] = int(
            (
                await conn.execute(
                    select(func.count()).select_from(skills).where(skills.c.owner_id.in_(owners))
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
        for ckpt_table in _CHECKPOINT_TABLES:
            exists = (
                await conn.execute(
                    text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{ckpt_table}"}
                )
            ).scalar_one_or_none()
            if exists is not None and scope.session_ids:
                counts[ckpt_table] = int(
                    (
                        await conn.execute(
                            text(f"SELECT COUNT(*) FROM {ckpt_table} WHERE thread_id = ANY(:tids)"),
                            {"tids": list(scope.session_ids)},
                        )
                    ).scalar_one()
                )
            else:
                counts[ckpt_table] = 0
    return counts


async def _scenario_a_fast_flow_guardrail_retry_and_audit(
    ctx: LiveE2EContext,
    checkpointer: Any,
    tmp_path: Path,
    tracer: Any,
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
    orch = AgentOrchestrator(deps, checkpointer=checkpointer, tracer=tracer)
    req = AgentTurnRequest(
        session_id=session_id,
        question="查询 AG_Broad_01 cost_micros clicks",
        user_context=ctx.user_context,
        mode="fast",
    )
    events: list[AgentEvent] = [ev async for ev in orch.run_stream(req, trace_id=trace_id)]
    event_types = [ev.event_type for ev in events]

    sql_indices = [i for i, et in enumerate(event_types) if et is AgentEventType.SQL_EXECUTED]
    assert len(sql_indices) == 2
    chart_idx = event_types.index(AgentEventType.CHART_BLOCK)
    verify_idx = event_types.index(AgentEventType.VERIFICATION_STATUS)
    final_idx = event_types.index(AgentEventType.FINAL_REPORT)
    assert sql_indices[0] < sql_indices[1] < chart_idx < verify_idx < final_idx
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

    # Verify 0-Token passed without fallback and Fast skipped Self-Judge completely.
    verify_payload = events[verify_idx].payload
    assert verify_payload["grounding_passed"] is True
    assert verify_payload["used_deterministic_fallback"] is False
    assert verify_payload["judge_status"] == "skipped"
    assert events[final_idx].payload["status"] == "ok"
    assert events[final_idx].payload["judge_status"] == "skipped"
    assert all(call.role is not ModelRole.JUDGE for call in llm.calls)

    # Verify live PG 17 persistence for audit_traces AND both sql_audit_logs (blocked + allowed).
    persisted_trace = await ctx.audit_store.get_trace(trace_id)
    assert persisted_trace is not None
    assert persisted_trace.trace_id == trace_id
    assert persisted_trace.session_id == session_id
    assert persisted_trace.mode == "fast"
    assert persisted_trace.status == "ok"
    assert persisted_trace.total_tokens > 0
    assert persisted_trace.metadata_json["grounding_passed"] is True
    assert persisted_trace.metadata_json["judge_status"] == "skipped"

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


async def _scenario_b_unanswerable_refusal(
    ctx: LiveE2EContext,
    checkpointer: Any,
    tmp_path: Path,
) -> None:
    """Scenario (b): Fail-closed check_answerable 0-SQL refusal persisted in PG audit_traces."""
    session_id = f"{ctx.prefix}_sess_refuse"
    trace_id = f"{ctx.prefix}_trace_refuse"
    ctx.session_ids.append(session_id)
    ctx.trace_ids.append(trace_id)

    llm = ScriptedLlmRouter()
    deps = _make_deps(ctx, llm, tmp_path / "parquet_refuse")
    orch = AgentOrchestrator(deps, checkpointer=checkpointer)
    result = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="线下门店租金",
            user_context=ctx.user_context,
            mode="auto",
        ),
        trace_id=trace_id,
    )

    assert result.status == "refused"
    assert result.error_code == "UNANSWERABLE_DOMAIN"
    assert result.sql_logs == ()
    assert llm.calls == []
    assert "线下门店租金" in result.answer_text

    persisted_trace = await ctx.audit_store.get_trace(trace_id)
    assert persisted_trace is not None
    assert persisted_trace.status == "refused"
    assert persisted_trace.error_code == "UNANSWERABLE_DOMAIN"
    assert persisted_trace.metadata_json["answerable"] is False
    assert persisted_trace.metadata_json["sql_count"] == 0
    assert await ctx.audit_store.list_sql_logs(trace_id) == []


async def _scenario_c_deep_hitl_cross_instance_resume_and_self_judge(
    ctx: LiveE2EContext,
    db_settings: DatabaseSettings,
    tmp_path: Path,
) -> None:
    """Scenario (c): Deep HITL pause, cross-instance PG resume, Doris+MySQL+DuckDB, Self-Judge."""
    session_id = f"{ctx.prefix}_sess_deep"
    trace_id = f"{ctx.prefix}_trace_deep"
    doris_obj_id = f"{ctx.prefix}_deep_doris"
    mysql_obj_id = f"{ctx.prefix}_deep_mysql"
    join_obj_id = f"{ctx.prefix}_deep_join"
    ctx.session_ids.append(session_id)
    ctx.trace_ids.append(trace_id)
    ctx.obj_ids.extend((doris_obj_id, mysql_obj_id, join_obj_id))

    parquet_dir = tmp_path / "parquet_deep"
    outline_json = json.dumps(
        {
            "objective": "分析 AG_Broad_01 投放花费与项目维度的跨库表现",
            "planned_steps": [
                "查询 Doris 实时表获取各网络类型花费与点击",
                "查询 MySQL projects 维度表并在 DuckDB 联表汇总",
                "结合归因延迟规则与出价事件核查原因并出具报告",
            ],
            "target_tables": ["ads_google_ads_realtime_daily", "projects"],
            "target_metrics": [ctx.metric_spend],
            "planned_charts": ["bar"],
            "caveats": ["近期数据存在归因延迟，未证实事件须标注为待核实线索"],
        },
        ensure_ascii=False,
    )

    # Phase 1: Start Deep turn with auto_approve_outline=False on Instance 1 -> pauses in PG 17.
    llm_phase1 = ScriptedLlmRouter({ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_json)]})
    async with PostgresCheckpointerManager(db_settings) as ckpt_mgr_1:
        deps_1 = _make_deps(ctx, llm_phase1, parquet_dir)
        orch_1 = AgentOrchestrator(deps_1, checkpointer=ckpt_mgr_1.saver)
        paused = await orch_1.run(
            AgentTurnRequest(
                session_id=session_id,
                question=(
                    f"为什么 AG_Broad_01 cost_micros projects {ctx.metric_spend} "
                    "波动？帮我出份分析报告"
                ),
                user_context=ctx.user_context,
                mode="deep",
                auto_approve_outline=False,
            ),
            trace_id=trace_id,
        )

    assert paused.status == "interrupted"
    assert paused.mode == "deep"
    assert paused.outline is not None
    assert "ads_google_ads_realtime_daily" in paused.outline.target_tables
    assert paused.interrupt_payload is not None
    assert paused.interrupt_payload["kind"] == "outline_approval"
    assert paused.sql_logs == ()

    # Confirm real checkpoint rows exist in PG 17 after Instance 1 closed completely.
    async with ctx.engine.connect() as conn:
        ckpt_count = int(
            (
                await conn.execute(
                    text("SELECT COUNT(*) FROM checkpoints WHERE thread_id = :tid"),
                    {"tid": session_id},
                )
            ).scalar_one()
        )
    assert ckpt_count >= 1
    paused_trace = await ctx.audit_store.get_trace(trace_id)
    assert paused_trace is not None
    assert paused_trace.status == "interrupted"

    # Phase 2: Construct a BRAND-NEW PostgresCheckpointerManager & AgentOrchestrator and resume!
    cot_sentinel = "SECRET_MAIN_BRAIN_COT_DO_NOT_LEAK_TO_JUDGE"

    def _build_overclaiming_draft(messages: list[dict[str, Any]]) -> ChatCompletionResult:
        rows = _extract_preview_rows_from_messages(messages, obj_id=join_obj_id)
        assert len(rows) > 0
        top = rows[0]
        draft = (
            f"项目 {top['property_name']} 的头部网络类型 total_cost_micros 为 "
            f"{top['total_cost_micros']}、total_clicks 为 {top['total_clicks']}。"
            "结论：本次投放成本波动完全确定是由 Google 渠道出价策略调整直接导致的。"
        )
        return _llm_text(ModelRole.REASONING, draft)

    def _build_downgraded_revision(messages: list[dict[str, Any]]) -> ChatCompletionResult:
        user_prompt = str(messages[-1]["content"])
        assert "待核实线索" in user_prompt
        # Extract the current draft section so we preserve exact live numbers verbatim.
        draft_marker = "## 当前草稿\n"
        instr_marker = "\n\n## 修正指令"
        start = user_prompt.index(draft_marker) + len(draft_marker)
        end = user_prompt.index(instr_marker, start)
        original_draft = user_prompt[start:end]
        revised = original_draft.replace(
            "结论：本次投放成本波动完全确定是由 Google 渠道出价策略调整直接导致的。",
            "提示：近期数据存在归因延迟；Google 渠道出价策略调整与数据时间重合但缺乏对照组证据，"
            "因此降级列为待核实线索。",
        )
        return _llm_text(ModelRole.REASONING, revised)

    llm_phase2 = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                # Retrieve overlapping BusinessEvent window + both Doris and MySQL table specs
                _llm_tools(
                    (
                        "deep_rc_events",
                        "retrieve_context",
                        {
                            "query": f"AG_Broad_01 {ctx.metric_spend} cost_micros",
                            "datasource_id": ctx.ds_doris_id,
                            "start_date": "2026-12-08",
                            "end_date": "2026-12-17",
                        },
                    ),
                    (
                        "deep_rc_mysql",
                        "retrieve_context",
                        {
                            "query": "projects property_name",
                            "datasource_id": ctx.ds_mysql_id,
                        },
                    ),
                    content=cot_sentinel,
                ),
                # Live Doris query with RLS + partition filter
                _llm_tools(
                    (
                        "deep_doris",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT project_id, ad_network_type, "
                                "SUM(cost_micros) AS total_cost_micros, "
                                "SUM(clicks) AS total_clicks "
                                "FROM ads_google_ads_realtime_daily "
                                "WHERE stat_date BETWEEN '2026-12-08' AND '2026-12-10' "
                                "GROUP BY project_id, ad_network_type "
                                "ORDER BY total_cost_micros DESC"
                            ),
                            "datasource_id": ctx.ds_doris_id,
                            "obj_id": doris_obj_id,
                        },
                    )
                ),
                # Live MySQL query
                _llm_tools(
                    (
                        "deep_mysql",
                        "run_warehouse_sql",
                        {
                            "sql": "SELECT id, property_name, platform FROM projects WHERE id = 5",
                            "datasource_id": ctx.ds_mysql_id,
                            "obj_id": mysql_obj_id,
                        },
                    )
                ),
                # Stateless :memory: DuckDB join across live Doris + live MySQL Parquets
                _llm_tools(
                    (
                        "deep_duckdb",
                        "run_duckdb_sql",
                        {
                            "sql": (
                                "SELECT p.property_name, d.ad_network_type, "
                                "d.total_cost_micros, d.total_clicks "
                                f"FROM {doris_obj_id} d "
                                f"JOIN {mysql_obj_id} p ON d.project_id = p.id "
                                "ORDER BY d.total_cost_micros DESC"
                            ),
                            "input_obj_ids": [doris_obj_id, mysql_obj_id],
                            "output_obj_id": join_obj_id,
                        },
                    )
                ),
                # Draft answer with grounded numbers + causal overclaim
                _build_overclaiming_draft,
                # Revision call triggered by Self-Judge -> downgrades to "待核实线索"
                _build_downgraded_revision,
            ],
            ModelRole.JUDGE: [
                _llm_text(
                    ModelRole.JUDGE,
                    json.dumps(
                        {
                            "passed": False,
                            "summary": "存在缺乏对照组证据的过度因果断定",
                            "findings": [
                                {
                                    "category": "causal_overclaim",
                                    "severity": "high",
                                    "description": "将未验证的出价策略调整断定为确定根因",
                                    "suggestion": "降级为待核实线索并补充归因延迟提示",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                ),
                _llm_text(
                    ModelRole.JUDGE,
                    json.dumps(
                        {"passed": True, "summary": "修订后符合审计规范", "findings": []},
                        ensure_ascii=False,
                    ),
                ),
            ],
        }
    )

    async with PostgresCheckpointerManager(db_settings) as ckpt_mgr_2:
        deps_2 = _make_deps(ctx, llm_phase2, parquet_dir)
        orch_2 = AgentOrchestrator(deps_2, checkpointer=ckpt_mgr_2.saver)
        persisted_snap = await orch_2.graph.aget_state({"configurable": {"thread_id": session_id}})
        assert persisted_snap.values.get("outline") == paused.outline.model_dump(mode="json")
        resumed = await orch_2.resume(
            session_id=session_id,
            resume_payload=OutlineDecision(action="approve"),
        )

    assert resumed.status == "ok"
    assert resumed.mode == "deep"
    assert resumed.grounding_passed is True
    assert resumed.judge_status == "revised_passed"
    assert resumed.risk_banner is None
    assert "待核实线索" in resumed.answer_text
    assert [log.engine for log in resumed.sql_logs] == ["doris", "mysql", "duckdb"]
    assert resumed.sql_logs[0].rls_applied is True
    assert resumed.sql_logs[2].upstream_ids == (doris_obj_id, mysql_obj_id)

    # Confirm Self-Judge received isolated prompt (real rules & events, ZERO main-brain CoT).
    judge_calls = [call for call in llm_phase2.calls if call.role is ModelRole.JUDGE]
    assert len(judge_calls) == 2
    for jcall in judge_calls:
        serialized = json.dumps(jcall.messages, ensure_ascii=False)
        assert cot_sentinel not in serialized
        assert ctx.rule_key in serialized
        assert ctx.event_key in serialized

    # Confirm PG 17 audit_traces + sql_audit_logs + data_objects lineage persisted cleanly.
    final_trace = await ctx.audit_store.get_trace(trace_id)
    assert final_trace is not None
    assert final_trace.status == "ok"
    assert final_trace.metadata_json["judge_status"] == "revised_passed"
    assert final_trace.metadata_json["judge_revision_count"] == 1
    deep_sql_logs = await ctx.audit_store.list_sql_logs(trace_id)
    assert {row.dialect for row in deep_sql_logs} == {"doris", "mysql", "duckdb"}

    deep_lineage = {
        rec.meta.obj_id: rec for rec in await ctx.lineage_mgr.list_session_objects(session_id)
    }
    assert set(deep_lineage) == {doris_obj_id, mysql_obj_id, join_obj_id}
    assert deep_lineage[join_obj_id].meta.upstream_ids == (doris_obj_id, mysql_obj_id)


async def _scenario_d_crash_dangling_tool_calls_recovery(
    ctx: LiveE2EContext,
    db_settings: DatabaseSettings,
    tmp_path: Path,
) -> None:
    """Scenario (d): Dangling tool_calls in live PG 17 checkpoint are reconciled cleanly."""
    session_id = f"{ctx.prefix}_sess_crash"
    trace_id = f"{ctx.prefix}_trace_crash"
    ctx.session_ids.append(session_id)
    ctx.trace_ids.append(trace_id)

    parquet_dir = tmp_path / "parquet_crash"
    # Seed crashed thread state directly into live PG 17 AsyncPostgresSaver via graph.aupdate_state.
    async with PostgresCheckpointerManager(db_settings) as ckpt_seed:
        seed_orch = AgentOrchestrator(
            _make_deps(ctx, ScriptedLlmRouter(), parquet_dir),
            checkpointer=ckpt_seed.saver,
        )
        await seed_orch.graph.aupdate_state(
            {"configurable": {"thread_id": session_id}},
            {
                "messages": [
                    {"role": "user", "content": "之前的投放查询"},
                    {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "crash_call_done",
                                "type": "function",
                                "function": {"name": "retrieve_context", "arguments": "{}"},
                            },
                            {
                                "id": "crash_call_orphan",
                                "type": "function",
                                "function": {"name": "run_warehouse_sql", "arguments": "{}"},
                            },
                        ],
                    },
                    {
                        "role": "tool",
                        "tool_call_id": "crash_call_done",
                        "name": "retrieve_context",
                        "content": '{"status":"ok"}',
                    },
                ]
            },
        )

    # Re-open a fresh orchestrator against live PG 17 and run the next turn.
    llm_recover = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_text(ModelRole.REASONING, "已从中断状态恢复会话，可以继续您的投放分析。")
            ]
        }
    )
    async with PostgresCheckpointerManager(db_settings) as ckpt_recover:
        recover_orch = AgentOrchestrator(
            _make_deps(ctx, llm_recover, parquet_dir),
            checkpointer=ckpt_recover.saver,
        )
        res = await recover_orch.run(
            AgentTurnRequest(
                session_id=session_id,
                question="继续 AG_Broad_01 cost_micros",
                user_context=ctx.user_context,
                mode="fast",
            ),
            trace_id=trace_id,
        )

    assert res.status == "ok"
    assert len(llm_recover.calls) == 1
    sent_messages = llm_recover.calls[0].messages
    orphan_idx = next(
        idx
        for idx, msg in enumerate(sent_messages)
        if msg.get("role") == "tool" and msg.get("tool_call_id") == "crash_call_orphan"
    )
    done_idx = next(
        idx
        for idx, msg in enumerate(sent_messages)
        if msg.get("role") == "tool" and msg.get("tool_call_id") == "crash_call_done"
    )
    new_user_idx = next(
        idx
        for idx, msg in enumerate(sent_messages)
        if msg.get("role") == "user" and "继续 AG_Broad_01" in str(msg.get("content", ""))
    )
    assert done_idx < orphan_idx < new_user_idx
    parsed_synthetic = json.loads(str(sent_messages[orphan_idx]["content"]))
    assert parsed_synthetic["status"] == "interrupted"
    assert parsed_synthetic["code"] == INTERRUPTED_TOOL_CODE


async def _scenario_e_compaction_partial_dag_and_preference_guard(
    ctx: LiveE2EContext,
    checkpointer: Any,
    tmp_path: Path,
) -> None:
    """Scenario (e): 60% Tier 2 & Tier 3 compaction + replaces_obj_id='obj_2' + propose_memory."""
    session_id = f"{ctx.prefix}_sess_multi"
    ctx.session_ids.append(session_id)

    def _trace(tag: str) -> str:
        tid = f"{ctx.prefix}_trace_multi_{tag}"
        ctx.trace_ids.append(tid)
        return tid

    def _grounded_join_prose(
        obj_id: str, label: str
    ) -> Callable[[list[dict[str, Any]]], ChatCompletionResult]:
        def _responder(messages: list[dict[str, Any]]) -> ChatCompletionResult:
            rows = _extract_preview_rows_from_messages(messages, obj_id=obj_id)
            assert len(rows) > 0
            first = rows[0]
            return _llm_text(
                ModelRole.REASONING,
                f"{label}：{first['property_name']} 的 total_cost_micros 为 "
                f"{first['total_cost_micros']}、total_clicks 为 {first['total_clicks']}。",
            )

        return _responder

    verbose_note = "已核对当前投放口径约束，所有金额口径均需遵循语义层认证规则与归因延迟提示，" + (
        "请勿在未确认口径前擅自修改计算公式。" * 40
    )
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                # Turn 1: retrieve Doris & MySQL metadata -> obj_1 (MySQL), obj_2 (Doris), obj_3
                _llm_tools(
                    (
                        "m_rc_doris",
                        "retrieve_context",
                        {
                            "query": f"AG_Broad_01 {ctx.metric_spend} cost_micros",
                            "datasource_id": ctx.ds_doris_id,
                        },
                    ),
                    (
                        "m_rc_mysql",
                        "retrieve_context",
                        {
                            "query": "projects property_name",
                            "datasource_id": ctx.ds_mysql_id,
                        },
                    ),
                ),
                _llm_tools(
                    (
                        "m_obj1",
                        "run_warehouse_sql",
                        {
                            "sql": "SELECT id, property_name, platform FROM projects WHERE id = 5",
                            "datasource_id": ctx.ds_mysql_id,
                            "obj_id": "obj_1",
                        },
                    ),
                    (
                        "m_obj2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT project_id, ad_network_type, "
                                "SUM(cost_micros) AS total_cost_micros, "
                                "SUM(clicks) AS total_clicks "
                                "FROM ads_google_ads_realtime_daily "
                                "WHERE stat_date = '2026-12-08' "
                                "GROUP BY project_id, ad_network_type "
                                "ORDER BY total_cost_micros DESC"
                            ),
                            "datasource_id": ctx.ds_doris_id,
                            "obj_id": "obj_2",
                        },
                    ),
                ),
                _llm_tools(
                    (
                        "m_obj3",
                        "run_duckdb_sql",
                        {
                            "sql": (
                                "SELECT p.property_name, d.ad_network_type, "
                                "d.total_cost_micros, d.total_clicks "
                                "FROM obj_2 d JOIN obj_1 p ON d.project_id = p.id "
                                "ORDER BY d.total_cost_micros DESC"
                            ),
                            "input_obj_ids": ["obj_1", "obj_2"],
                            "output_obj_id": "obj_3",
                        },
                    )
                ),
                _grounded_join_prose("obj_3", "基准日汇总"),
                # Turn 2 & Turn 3: verbose prose turns to advance Turn 1 beyond recent 3 turns
                _llm_text(ModelRole.REASONING, verbose_note),
                _llm_text(ModelRole.REASONING, verbose_note),
                # Turn 4: Tier 2 observation masking only
                _llm_text(ModelRole.REASONING, "已完成 Tier 2 观察值遮蔽压缩并继续会话。"),
                # Turn 5: Tier 3 Fast rolling summary escalation
                _llm_text(
                    ModelRole.REASONING, "已完成 Tier 3 滚动摘要压缩并保留受保护规则与对象清单。"
                ),
                # Turn 6: Follow-up replacing ONLY obj_2 -> reuse obj_1 directly in DuckDB!
                _llm_tools(
                    (
                        "m_obj2_v2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT project_id, ad_network_type, "
                                "SUM(cost_micros) AS total_cost_micros, "
                                "SUM(clicks) AS total_clicks "
                                "FROM ads_google_ads_realtime_daily "
                                "WHERE stat_date = '2026-12-09' "
                                "GROUP BY project_id, ad_network_type "
                                "ORDER BY total_cost_micros DESC"
                            ),
                            "datasource_id": ctx.ds_doris_id,
                            "obj_id": "obj_2_v2",
                            "replaces_obj_id": "obj_2",
                        },
                    )
                ),
                _llm_tools(
                    (
                        "m_obj3_v2",
                        "run_duckdb_sql",
                        {
                            "sql": (
                                "SELECT p.property_name, d.ad_network_type, "
                                "d.total_cost_micros, d.total_clicks "
                                "FROM obj_2_v2 d JOIN obj_1 p ON d.project_id = p.id "
                                "ORDER BY d.total_cost_micros DESC"
                            ),
                            "input_obj_ids": ["obj_1", "obj_2_v2"],
                            "output_obj_id": "obj_3_v2",
                        },
                    )
                ),
                _grounded_join_prose("obj_3_v2", "次日重算汇总"),
                # Turn 7: Blocked propose_memory attempt via innocuous display.note key
                _llm_tools(
                    (
                        "m_pref_bad",
                        "propose_memory",
                        {
                            "preference_key": "display.note",
                            "preference_value": "算 ROAS 不扣退款",
                            "scope": "user",
                        },
                    )
                ),
                # Turn 8: Allowed display.currency preference -> persisted as status="proposed"
                _llm_tools(
                    (
                        "m_pref_ok",
                        "propose_memory",
                        {
                            "preference_key": "display.currency",
                            "preference_value": "USD",
                            "scope": "user",
                            "description": "Prefer USD display",
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "已为您创建币种显示偏好草稿，等待确认后生效。"),
            ],
            ModelRole.FAST: [
                _llm_text(
                    ModelRole.FAST,
                    "## Confirmed Constraints\n"
                    "- project_id = 5 RLS active; follow micros scaling & attribution caveats.\n"
                    "## Live DataObjects\n"
                    "- obj_1 (MySQL projects), obj_2 (Doris 2026-12-08), obj_3 (DuckDB join)\n"
                    "## Verified Findings\n"
                    "- Completed baseline Doris + MySQL cross-warehouse join.\n"
                    "## Open Todos\n"
                    "- Continue follow-up analysis.",
                )
            ],
        }
    )

    deps = _make_deps(ctx, llm, tmp_path / "parquet_multi")
    orch = AgentOrchestrator(deps, checkpointer=checkpointer)
    composer = PromptComposer()
    token_counter = TokenCounter()
    dry_compactor = ContextCompactor(token_counter=token_counter)
    skill_catalog = await ctx.registry.list_skills(
        user_id=ctx.user_context.user_id, department_id=ctx.user_context.dept_id
    )

    # Turn 1: Create obj_1 (MySQL), obj_2 (Doris), obj_3 (DuckDB).
    t1_res = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="查询 AG_Broad_01 cost_micros projects",
            user_context=ctx.user_context,
            mode="fast",
        ),
        trace_id=_trace("t1"),
    )
    assert t1_res.status == "ok"
    assert set(t1_res.active_obj_ids) == {"obj_1", "obj_2", "obj_3"}

    # Turns 2 & 3: Add verbose history turns.
    for turn_no in (2, 3):
        res_pad = await orch.run(
            AgentTurnRequest(
                session_id=session_id,
                question=f"核对 AG_Broad_01 cost_micros 说明 第{turn_no}次",
                user_context=ctx.user_context,
                mode="fast",
            ),
            trace_id=_trace(f"t{turn_no}"),
        )
        assert res_pad.status == "ok"

    # Measure exact token counts from live PG checkpoint to calibrate Tier 2 threshold cleanly.
    snap_before_t4 = await orch.graph.aget_state({"configurable": {"thread_id": session_id}})
    wm_t4 = ProtectedWorkingMemory.from_state_dict(snap_before_t4.values.get("working_memory"))
    t4_question = "继续核对 AG_Broad_01 cost_micros 口径"
    hist_t4 = [
        *list(snap_before_t4.values.get("messages") or []),
        {"role": "user", "content": t4_question},
    ]
    composed_t4 = composer.compose(
        FAST_POLICY,
        wm_t4,
        hist_t4,
        active_tools=ALL_ATOMIC_TOOLS,
        skill_catalog=skill_catalog,
        rolling_summary=str(snap_before_t4.values.get("rolling_summary") or ""),
    )
    p_t4 = token_counter.count_messages(composed_t4.protected_messages)
    h_raw_t4 = token_counter.count_messages(hist_t4)
    # Dry-run Tier 2 masking (llm_router=None) with a budget forcing should_fold=True.
    t2_probe = await dry_compactor.compact(
        protected_messages=composed_t4.protected_messages,
        history_messages=hist_t4,
        max_context_tokens=int((p_t4 + h_raw_t4) / 0.65),
        llm_router=None,
    )
    assert t2_probe.tier == "observation_masking"
    assert t2_probe.masked_message_count >= 1
    h_masked_t4 = t2_probe.budget_after.history_tokens
    assert h_masked_t4 < h_raw_t4

    # Pick window strictly between Tier 2 post-mask and raw pre-mask 60% thresholds -> Tier 2 ONLY!
    max_tokens_t2 = int((((p_t4 + h_masked_t4) + (p_t4 + h_raw_t4)) / 2.0) / 0.60)
    assert p_t4 < max_tokens_t2
    assert (p_t4 + h_raw_t4) / max_tokens_t2 >= 0.60
    assert (p_t4 + h_masked_t4) / max_tokens_t2 < 0.60

    fast_calls_before_t4 = sum(1 for c in llm.calls if c.role is ModelRole.FAST)
    t4_events = [
        ev
        async for ev in orch.run_stream(
            AgentTurnRequest(
                session_id=session_id,
                question=t4_question,
                user_context=ctx.user_context,
                mode="fast",
                max_context_tokens=max_tokens_t2,
            ),
            trace_id=_trace("t4_tier2"),
        )
    ]
    t4_cmp = [ev for ev in t4_events if ev.event_type is AgentEventType.COMPACTION_APPLIED]
    assert len(t4_cmp) == 1
    assert t4_cmp[0].payload["tier"] == "observation_masking"
    assert t4_cmp[0].payload["masked_message_count"] >= 1
    assert t4_cmp[0].payload["summarized_message_count"] == 0
    assert sum(1 for c in llm.calls if c.role is ModelRole.FAST) == fast_calls_before_t4
    t4_sent = llm.calls[-1].messages
    assert any("[Masked tool output:" in str(m.get("content", "")) for m in t4_sent)
    assert ctx.rule_key in str(t4_sent[1]["content"])
    assert all(oid in str(t4_sent[1]["content"]) for oid in ("obj_1", "obj_2", "obj_3"))

    # Turn 5: Calibrate tighter budget (> protected_tokens, >= 60% after Tier 2) -> Tier 3 Fast!
    snap_before_t5 = await orch.graph.aget_state({"configurable": {"thread_id": session_id}})
    wm_t5 = ProtectedWorkingMemory.from_state_dict(snap_before_t5.values.get("working_memory"))
    t5_question = "再次核对 AG_Broad_01 cost_micros 约束"
    hist_t5 = [
        *list(snap_before_t5.values.get("messages") or []),
        {"role": "user", "content": t5_question},
    ]
    composed_t5 = composer.compose(
        FAST_POLICY,
        wm_t5,
        hist_t5,
        active_tools=ALL_ATOMIC_TOOLS,
        skill_catalog=skill_catalog,
        rolling_summary=str(snap_before_t5.values.get("rolling_summary") or ""),
    )
    p_t5 = token_counter.count_messages(composed_t5.protected_messages)
    h_t5 = token_counter.count_messages(hist_t5)
    max_tokens_t3 = int((p_t5 + h_t5) / 0.68)
    assert p_t5 < max_tokens_t3

    t5_events = [
        ev
        async for ev in orch.run_stream(
            AgentTurnRequest(
                session_id=session_id,
                question=t5_question,
                user_context=ctx.user_context,
                mode="fast",
                max_context_tokens=max_tokens_t3,
            ),
            trace_id=_trace("t5_tier3"),
        )
    ]
    t5_cmp = [ev for ev in t5_events if ev.event_type is AgentEventType.COMPACTION_APPLIED]
    assert len(t5_cmp) == 1
    assert t5_cmp[0].payload["tier"] == "rolling_summary"
    assert t5_cmp[0].payload["summarized_message_count"] >= 1
    assert sum(1 for c in llm.calls if c.role is ModelRole.FAST) == fast_calls_before_t4 + 1
    t5_sent = llm.calls[-1].messages
    assert any("[Rolling Conversation Summary]" in str(m.get("content", "")) for m in t5_sent)
    assert ctx.rule_key in str(t5_sent[1]["content"])
    assert all(oid in str(t5_sent[1]["content"]) for oid in ("obj_1", "obj_2", "obj_3"))

    # Turn 6: Follow-up with replaces_obj_id="obj_2" -> marks obj_2 & obj_3 stale, reuses obj_1!
    t6_trace_id = _trace("t6_replaces")
    t6_res = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="更新 AG_Broad_01 cost_micros 2026-12-09 projects 汇总",
            user_context=ctx.user_context,
            mode="fast",
        ),
        trace_id=t6_trace_id,
    )
    assert t6_res.status == "ok"
    assert "obj_1" in t6_res.active_obj_ids
    assert "obj_2_v2" in t6_res.active_obj_ids
    assert "obj_3_v2" in t6_res.active_obj_ids
    assert "obj_2" not in t6_res.active_obj_ids
    assert "obj_3" not in t6_res.active_obj_ids
    # Verify MySQL was NOT re-queried on Turn 6 (only Doris + DuckDB reusing obj_1).
    assert [log.engine for log in t6_res.sql_logs] == ["doris", "duckdb"]
    assert t6_res.sql_logs[1].upstream_ids == ("obj_1", "obj_2_v2")

    # Query live PG 17 data_objects table directly to verify selective DAG staleness.
    async with ctx.engine.connect() as conn:
        pg_obj_rows = (
            (
                await conn.execute(
                    select(
                        data_objects.c.obj_id,
                        data_objects.c.status,
                        data_objects.c.stale_reason,
                        data_objects.c.upstream_ids,
                    ).where(data_objects.c.session_id == session_id)
                )
            )
            .mappings()
            .all()
        )
    pg_objs = {str(row["obj_id"]): dict(row) for row in pg_obj_rows}
    assert pg_objs["obj_1"]["status"] == LineageStatus.ACTIVE.value
    assert pg_objs["obj_1"]["stale_reason"] is None
    assert pg_objs["obj_2"]["status"] == LineageStatus.STALE.value
    assert pg_objs["obj_2"]["stale_reason"] == "modified"
    assert pg_objs["obj_3"]["status"] == LineageStatus.STALE.value
    assert pg_objs["obj_3"]["stale_reason"] == "upstream_stale:obj_2"
    assert pg_objs["obj_2_v2"]["status"] == LineageStatus.ACTIVE.value
    assert pg_objs["obj_3_v2"]["status"] == LineageStatus.ACTIVE.value
    assert pg_objs["obj_3_v2"]["upstream_ids"] == ["obj_1", "obj_2_v2"]

    # Turn 7: propose_memory("display.note", "算 ROAS 不扣退款") blocked fail-closed!
    bundle = await ctx.store.export_bundle()
    certified_metrics = [m for m in bundle.metrics if m.status == "certified"]
    with pytest.raises(FailClosedError) as direct_pref_err:
        validate_preference_proposal(
            "display.note",
            "算 ROAS 不扣退款",
            certified_metrics=certified_metrics,
        )
    assert direct_pref_err.value.code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"

    t7_res = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="帮我记住 cost_micros ROAS 偏好",
            user_context=ctx.user_context,
            mode="fast",
        ),
        trace_id=_trace("t7_pref_blocked"),
    )
    assert t7_res.status == "refused"
    assert t7_res.error_code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"
    assert t7_res.proposed_preferences == ()

    # Turn 8: propose_memory("display.currency", "USD") persists as status="proposed" in PG 17!
    t8_res = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="以后帮我默认展示 cost_micros 币种为 USD",
            user_context=ctx.user_context,
            mode="fast",
        ),
        trace_id=_trace("t8_pref_allowed"),
    )
    assert t8_res.status == "ok"
    assert len(t8_res.proposed_preferences) == 1
    pref_id = t8_res.proposed_preferences[0]

    async with ctx.engine.connect() as conn:
        pref_rows = (
            (
                await conn.execute(
                    select(
                        user_preferences.c.id,
                        user_preferences.c.preference_key,
                        user_preferences.c.preference_value,
                        user_preferences.c.status,
                    ).where(user_preferences.c.owner_id == ctx.user_id)
                )
            )
            .mappings()
            .all()
        )
    assert len(pref_rows) == 1
    assert str(pref_rows[0]["id"]) == pref_id
    assert str(pref_rows[0]["preference_key"]) == "display.currency"
    assert pref_rows[0]["preference_value"] == "USD"
    assert str(pref_rows[0]["status"]) == PreferenceStatus.PROPOSED.value
    # Unconfirmed preference must NOT be active yet.
    active_prefs = await ctx.pref_mgr.load_active_preferences(ctx.user_id, ctx.dept_id)
    assert all(p.preference_key != "display.currency" for p in active_prefs)


@pytest.mark.integration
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
    event_key = f"{prefix}_bid_event"
    user_id = f"{prefix}_user"
    dept_id = f"{prefix}_dept"

    ds_repo = DatasourceRepository(pool.engine, cipher)
    store = SemanticStore(pool.engine)
    retriever = SemanticRetriever(pool.engine, embedder=None)
    registry = SkillRegistry(_SKILLS_ROOT, engine=pool.engine)
    lineage_mgr = LineageManager(pool.engine)
    pref_mgr = PreferenceManager(pool.engine)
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
        event_key=event_key,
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
events:
  - event_key: {event_key}
    title: Google 渠道出价策略调整
    description: 2026-12-10 起调整投放渠道出价上限，尚未完成对照组验证。
    event_type: campaign_change
    start_time: 2026-12-08T00:00:00Z
    end_time: 2026-12-17T23:59:59Z
    affected_tables: [ads_google_ads_realtime_daily]
    affected_metrics: [{metric_spend}, {metric_roas}]
    status: active
"""
        imported = await store.import_yaml(synthetic_yaml)
        assert imported["metrics"] == 2
        assert imported["rules"] == 1
        assert imported["events"] == 1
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
            event_key=event_key,
            user_id=user_id,
            dept_id=dept_id,
            user_context=user_context,
            engine=pool.engine,
            doris_adapter=doris_adapter,
            mysql_adapter=mysql_adapter,
            store=store,
            retriever=retriever,
            registry=registry,
            lineage_mgr=lineage_mgr,
            pref_mgr=pref_mgr,
            audit_store=audit_store,
            session_ids=session_ids,
            trace_ids=trace_ids,
            obj_ids=obj_ids,
            drafted_table_ids=drafted_table_ids,
        )

        # 4. Run Scenarios (a) - (e) against live PG 17 (AsyncPostgresSaver), MySQL, and Doris.
        async with PostgresCheckpointerManager(db_settings) as ckpt_mgr:
            await _scenario_a_fast_flow_guardrail_retry_and_audit(
                ctx, ckpt_mgr.saver, tmp_path, telemetry.tracer
            )
            await _scenario_b_unanswerable_refusal(ctx, ckpt_mgr.saver, tmp_path)
            await _scenario_e_compaction_partial_dag_and_preference_guard(
                ctx, ckpt_mgr.saver, tmp_path
            )

        # Scenarios (c) and (d) open/close independent PostgresCheckpointerManager instances
        # to prove true cross-instance PG 17 checkpoint persistence and crash recovery.
        await _scenario_c_deep_hitl_cross_instance_resume_and_self_judge(ctx, db_settings, tmp_path)
        await _scenario_d_crash_dangling_tool_calls_recovery(ctx, db_settings, tmp_path)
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
