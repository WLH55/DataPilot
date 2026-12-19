"""Offline L1 unit tests for AgentOrchestrator and LangGraph StateGraph kernel."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from datapilot.agent import (
    AUDIT_RISK_BANNER_TITLE,
    BRAKE_MAX_IDENTICAL_CALLS,
    BRAKE_MAX_OUTLINE_REVISIONS,
    BRAKE_MAX_SQL_RETRIES,
    BRAKE_MAX_STEPS,
    INTERRUPTED_TOOL_CODE,
    AgentEvent,
    AgentEventType,
    AgentOrchestrator,
    AgentTurnRequest,
    AskUserDecision,
    OutlineDecision,
    ToolRuntimeDeps,
    resolve_mode,
)
from datapilot.core.contracts import Additivity, ChartType, LogicalDataType
from datapilot.core.errors import FailClosedError, RetryableTransientError
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult
from datapilot.data.executor import DataExecutor
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage, ToolCallRequest
from datapilot.memory.lineage import LineageManager
from datapilot.memory.models import LineageStatus, PreferenceScope
from datapilot.memory.preferences import PreferenceManager
from datapilot.observability.audit import AuditStore
from datapilot.observability.tracing import setup_telemetry
from datapilot.semantic.models import (
    AnswerabilityResult,
    BusinessEvent,
    BusinessRule,
    ColumnCatalogEntry,
    MetricRoute,
    RetrievedContext,
    SemanticBundle,
    SemanticMetric,
    TableCatalogEntry,
)
from datapilot.semantic.skills import SkillRegistry

SKILLS_ROOT = Path(__file__).resolve().parents[2] / "skills"


@dataclass(frozen=True, slots=True)
class RecordedLlmCall:
    role: ModelRole
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None
    response_format: dict[str, Any] | None


class ScriptedLlmRouter:
    """Deterministic role-aware Fake LLM router for offline orchestrator tests."""

    def __init__(
        self,
        responses_by_role: Mapping[ModelRole, Sequence[ChatCompletionResult | Exception]]
        | None = None,
        *,
        sequence: Sequence[ChatCompletionResult | Exception] | None = None,
    ) -> None:
        self._by_role: dict[ModelRole, list[ChatCompletionResult | Exception]] = {
            role: list(items) for role, items in (responses_by_role or {}).items()
        }
        self._sequence: list[ChatCompletionResult | Exception] = list(sequence or ())
        self.calls: list[RecordedLlmCall] = []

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
            RecordedLlmCall(
                role=role,
                messages=normalized,
                tools=[dict(t) for t in tools] if tools is not None else None,
                response_format=dict(response_format) if response_format is not None else None,
            )
        )
        if role in self._by_role and self._by_role[role]:
            nxt = self._by_role[role].pop(0)
        elif self._sequence:
            nxt = self._sequence.pop(0)
        else:
            raise AssertionError(f"Unexpected LLM call for role={role.value} (#{len(self.calls)})")
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


class FakeWarehouseAdapter:
    """Offline warehouse adapter returning deterministic query results."""

    def __init__(
        self,
        *,
        dialect: str = "mysql",
        columns: tuple[str, ...] = ("dt", "channel", "spend", "revenue"),
        rows: list[dict[str, Any]] | None = None,
        results_by_sql_substring: Mapping[str, tuple[tuple[str, ...], list[dict[str, Any]]]]
        | None = None,
    ) -> None:
        self._dialect = dialect
        self._columns = columns
        self._rows = rows if rows is not None else []
        self._by_sub = dict(results_by_sql_substring or {})
        self.executed_sqls: list[str] = []

    @property
    def dialect(self) -> str:
        return self._dialect

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        return CostCheckResult(allowed=True, dialect=self._dialect, summary="ok")

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        self.executed_sqls.append(sql)
        lower_sql = sql.lower()
        for key, (cols, rows) in self._by_sub.items():
            if key.lower() in lower_sql:
                return RawQueryResult(
                    columns=cols,
                    rows=list(rows[:max_rows]),
                    truncated=False,
                    elapsed_ms=8.5,
                )
        return RawQueryResult(
            columns=self._columns,
            rows=list(self._rows[:max_rows]),
            truncated=False,
            elapsed_ms=8.5,
        )

    async def show_create_table(self, table_fqn: str) -> str:
        return f"CREATE TABLE {table_fqn} (dt DATE)"


class FakeSemanticRetriever:
    """Offline retriever supporting programmable answerability and semantic packets."""

    def __init__(
        self,
        ctx: RetrievedContext,
        *,
        answerability: AnswerabilityResult | None = None,
    ) -> None:
        self._ctx = ctx
        self._answerability = answerability or AnswerabilityResult(
            answerable=True,
            coverage=1.0,
            required_entities=("spend",),
            covered_entities=("spend",),
            missing_entities=(),
            reason="All entities covered.",
        )
        self.retrieve_calls: list[str] = []
        self.answerable_calls: list[str] = []

    async def retrieve_context(
        self,
        question: str,
        *,
        datasource_id: str | None = None,
        date_range: tuple[datetime, datetime] | None = None,
        table_limit: int = 6,
        metric_limit: int = 5,
        term_limit: int = 5,
        fewshot_limit: int = 3,
        catalog_fallback_max_tables: int = 50,
    ) -> RetrievedContext:
        del datasource_id, date_range, table_limit, metric_limit, term_limit, fewshot_limit
        del catalog_fallback_max_tables
        self.retrieve_calls.append(question)
        return self._ctx

    async def check_answerable(
        self,
        question: str,
        *,
        entity_extractor: Any = None,
        min_coverage: float = 1.0,
    ) -> AnswerabilityResult:
        del entity_extractor, min_coverage
        self.answerable_calls.append(question)
        return self._answerability


class FakeSemanticStore:
    def __init__(self, bundle: SemanticBundle) -> None:
        self._bundle = bundle

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle:
        del datasource_id
        return self._bundle


def _llm_text(
    role: ModelRole,
    content: str,
    *,
    prompt_tokens: int = 80,
    completion_tokens: int = 30,
) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=role,
        model=f"fake-{role.value}",
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        latency_ms=10.0,
        finish_reason="stop",
    )


def _llm_tools(
    *calls: tuple[str, str, dict[str, Any]],
    content: str = "",
    prompt_tokens: int = 90,
    completion_tokens: int = 25,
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
        latency_ms=12.0,
        finish_reason="tool_calls",
    )


def _sample_user_context() -> UserContext:
    return UserContext(
        user_id="analyst-1",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "analytics.fact_ads": TableGrant(
                allowed_columns=frozenset({"dt", "channel", "spend", "revenue", "country"}),
                pii_columns=frozenset({"user_phone"}),
                row_filters=(RowFilter(column="country", op="eq", values=("US",)),),
            ),
            "analytics.dim_channel": TableGrant(
                allowed_columns=frozenset({"channel", "channel_group"}),
            ),
        },
    )


def _sample_retrieved_context() -> RetrievedContext:
    now = datetime(2026, 6, 15, 8, 0, tzinfo=UTC)
    fact_ads = TableCatalogEntry(
        id="tbl-ads",
        datasource_id="default",
        dialect="mysql",
        table_fqn="analytics.fact_ads",
        display_name="Ad Performance Fact",
        table_role="fact",
        primary_key=("dt", "channel"),
        partition_column="dt",
        partition_format="date",
        max_partition_span_days=90,
        time_columns=("dt",),
        status="certified",
        columns=(
            ColumnCatalogEntry(
                column_name="dt",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="channel",
                data_type="varchar(64)",
                logical_type=LogicalDataType.DIMENSION,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="country",
                data_type="varchar(16)",
                logical_type=LogicalDataType.DIMENSION,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="spend",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="revenue",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="user_phone",
                data_type="varchar(32)",
                logical_type=LogicalDataType.DIMENSION,
                is_pii=True,
                status="certified",
            ),
        ),
    )
    dim_channel = TableCatalogEntry(
        id="tbl-dim",
        datasource_id="default",
        dialect="mysql",
        table_fqn="analytics.dim_channel",
        display_name="Channel Dimension",
        table_role="dimension",
        primary_key=("channel",),
        status="certified",
        columns=(
            ColumnCatalogEntry(
                column_name="channel",
                data_type="varchar(64)",
                logical_type=LogicalDataType.DIMENSION,
                is_primary_key=True,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="channel_group",
                data_type="varchar(64)",
                logical_type=LogicalDataType.DIMENSION,
                status="certified",
            ),
        ),
    )
    roas_metric = SemanticMetric(
        id="m-roas",
        name="roas",
        display_name="ROAS",
        synonyms=("广告回报率",),
        expression="SUM(revenue) / NULLIF(SUM(spend), 0)",
        additivity=Additivity.NON_ADDITIVE,
        routes=(
            MetricRoute(
                table_fqn="analytics.fact_ads",
                priority=1,
                expression="SUM(revenue) / NULLIF(SUM(spend), 0)",
                grain=("dt", "channel"),
            ),
        ),
        status="certified",
    )
    rule = BusinessRule(
        id="r-1",
        rule_key="attribution_maturity",
        name="7日归因成熟度提示",
        rule_body="近3天收入数据尚未完全归因成熟，分析报告必须标注归因延迟提示。",
        applies_to_metrics=("roas",),
        severity="warning",
    )
    event = BusinessEvent(
        id="e-1",
        event_key="pricing_experiment_0610",
        title="渠道出价策略调整",
        description="6月10日起调整搜索渠道出价上限，尚未完成对照组验证。",
        start_time=now - timedelta(days=5),
        end_time=now - timedelta(days=1),
        affected_metrics=("roas",),
    )
    return RetrievedContext(
        tables=(fact_ads, dim_channel),
        table_specs={
            fact_ads.table_fqn: fact_ads.to_guardrail_spec(),
            dim_channel.table_fqn: dim_channel.to_guardrail_spec(),
        },
        metrics=(roas_metric,),
        rules=(rule,),
        events=(event,),
        catalog_directory=("analytics.fact_ads", "analytics.dim_channel"),
    )


def _build_deps(
    tmp_path: Path,
    llm_router: ScriptedLlmRouter,
    *,
    adapter: FakeWarehouseAdapter | None = None,
    retriever: FakeSemanticRetriever | None = None,
    audit_store: AuditStore | None = None,
    lineage_manager: LineageManager | None = None,
    preference_manager: PreferenceManager | None = None,
) -> tuple[
    ToolRuntimeDeps, FakeWarehouseAdapter, FakeSemanticRetriever, AuditStore, LineageManager
]:
    ctx = _sample_retrieved_context()
    wh = adapter or FakeWarehouseAdapter(
        rows=[
            {"dt": "2026-06-14", "channel": "search", "spend": 100.0, "revenue": 250.0},
            {"dt": "2026-06-15", "channel": "social", "spend": 50.0, "revenue": 100.0},
        ]
    )
    ret = retriever or FakeSemanticRetriever(ctx)
    audit = audit_store or AuditStore()
    lineage = lineage_manager or LineageManager()
    prefs = preference_manager or PreferenceManager()
    skills = SkillRegistry(skills_root=SKILLS_ROOT)
    store = ParquetStore(tmp_path / "parquet")
    executor = DataExecutor(store)
    deps = ToolRuntimeDeps(
        llm_router=llm_router,
        retriever=ret,
        data_executor=executor,
        adapters={"default": wh},
        semantic_store=FakeSemanticStore(
            SemanticBundle(tables=ctx.tables, metrics=ctx.metrics, rules=ctx.rules)
        ),
        skill_registry=skills,
        lineage_manager=lineage,
        preference_manager=prefs,
        audit_store=audit,
    )
    return deps, wh, ret, audit, lineage


async def test_mode_selection_explicit_overrides_and_auto_routing() -> None:
    classifier_calls: list[str] = []

    async def _classifier(question: str) -> Any:
        classifier_calls.append(question)
        return "deep" if "全面" in question or "拆" in question else "fast"

    # Explicit fast beats attribution phrasing and never invokes classifier.
    p1 = await resolve_mode(
        "fast", "为什么上周 ROAS 跌了？帮我出份分析报告", mode_classifier=_classifier
    )
    assert p1 == FAST_POLICY
    assert classifier_calls == []

    # Explicit deep beats simple lookup and never invokes classifier.
    p2 = await resolve_mode("deep", "查一下昨天总花费", mode_classifier=_classifier)
    assert p2 == DEEP_POLICY
    assert classifier_calls == []

    # Auto heuristic catches attribution/report intent -> DEEP_POLICY without extra LLM call.
    p3 = await resolve_mode("auto", "为什么上周美区 Google 投放 ROAS 跌了？帮我出份分析报告")
    assert p3 == DEEP_POLICY

    # Auto simple lookup -> FAST_POLICY by default.
    p4 = await resolve_mode("auto", "查看最近7天每天的花费趋势")
    assert p4 == FAST_POLICY

    # Ambiguous query invokes injectable classifier when provided.
    p5 = await resolve_mode("auto", "帮我拆一下渠道表现", mode_classifier=_classifier)
    assert p5 == DEEP_POLICY
    assert len(classifier_calls) == 1

    # Classifier outage falls back gracefully to FAST_POLICY.
    async def _broken_classifier(question: str) -> Any:
        raise RetryableTransientError("LLM_TIMEOUT", f"timeout for {question}")

    p6 = await resolve_mode("auto", "看看渠道表现", mode_classifier=_broken_classifier)
    assert p6 == FAST_POLICY


async def test_unanswerable_refusal_zero_sql_and_partial_coverage_disclosure(
    tmp_path: Path,
) -> None:
    telemetry = setup_telemetry("datapilot-test")
    llm = ScriptedLlmRouter()
    unanswerable_ret = FakeSemanticRetriever(
        _sample_retrieved_context(),
        answerability=AnswerabilityResult(
            answerable=False,
            coverage=0.0,
            required_entities=("offline_store_sales",),
            covered_entities=(),
            missing_entities=("offline_store_sales",),
            reason="Entity not mapped in semantic catalog.",
        ),
    )
    deps, wh, _, audit, _ = _build_deps(tmp_path, llm, retriever=unanswerable_ret)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver(), tracer=telemetry.tracer)

    req = AgentTurnRequest(
        session_id="sess-unanswerable",
        question="上周线下门店销售额是多少？",
        user_context=_sample_user_context(),
        mode="auto",
    )
    events = [ev async for ev in orch.run_stream(req, trace_id="trace-refuse-1")]
    event_types = [ev.event_type for ev in events]
    assert event_types == [
        AgentEventType.MODE_SELECTED,
        AgentEventType.ANSWERABLE_CHECKED,
        AgentEventType.FINAL_REPORT,
    ]
    assert events[-1].payload["status"] == "refused"
    assert "offline_store_sales" in events[-1].payload["answer_text"]
    assert wh.executed_sqls == []
    assert llm.calls == []

    trace_row = await audit.get_trace("trace-refuse-1")
    assert trace_row is not None
    assert trace_row.status == "refused"
    assert trace_row.error_code == "UNANSWERABLE_DOMAIN"
    assert trace_row.metadata_json["answerable"] is False
    assert trace_row.metadata_json["answerable_coverage"] == 0.0
    spans = telemetry.exporter.get_finished_spans(trace_id="trace-refuse-1")
    assert len(spans) == 1
    assert spans[0].name == "agent.turn"

    # Partial coverage (0 < coverage < 1.0) must NOT refuse; injects missing_entities into prompt.
    llm_partial = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_text(ModelRole.REASONING, "当前仅覆盖线上广告花费，线下门店销售缺失无法查询。")
            ]
        }
    )
    partial_ret = FakeSemanticRetriever(
        _sample_retrieved_context(),
        answerability=AnswerabilityResult(
            answerable=False,
            coverage=0.5,
            required_entities=("spend", "offline_store_sales"),
            covered_entities=("spend",),
            missing_entities=("offline_store_sales",),
            reason="Partial coverage.",
        ),
    )
    deps2, _, _, _, _ = _build_deps(tmp_path / "p2", llm_partial, retriever=partial_ret)
    orch2 = AgentOrchestrator(deps2, checkpointer=InMemorySaver())
    res2 = await orch2.run(
        AgentTurnRequest(
            session_id="sess-partial",
            question="对比线上花费和线下门店销售",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert res2.status == "ok"
    assert len(llm_partial.calls) == 1
    working_board_msg = llm_partial.calls[0].messages[1]["content"]
    assert "offline_store_sales" in working_board_msg


async def test_fast_full_flow_sql_retry_chart_streaming_and_zero_judge(tmp_path: Path) -> None:
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("c1", "retrieve_context", {"query": "近7天广告花费"})),
                # Step 2: missing partition predicate -> guardrail yellow card (recoverable)
                _llm_tools(
                    (
                        "c2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads GROUP BY dt"
                            ),
                            "obj_id": "obj_spend",
                        },
                    )
                ),
                # Step 3: corrected SQL with partition predicate -> executes + RLS applied
                _llm_tools(
                    (
                        "c3",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' GROUP BY dt"
                            ),
                            "obj_id": "obj_spend",
                        },
                    )
                ),
                # Step 4: emit pure-data ChartSpec
                _llm_tools(
                    (
                        "c4",
                        "render_report_block",
                        {
                            "obj_id": "obj_spend",
                            "chart_type": "line",
                            "title": "Daily Ad Spend",
                            "encodings": {"x": "dt", "y": ["spend"]},
                        },
                    )
                ),
                # Step 5: grounded final prose (100 + 50 = 150)
                _llm_text(
                    ModelRole.REASONING,
                    "2026-06-14 花费 100.0，2026-06-15 花费 50.0，合计花费 150.0。",
                ),
            ]
        }
    )
    adapter = FakeWarehouseAdapter(
        columns=("dt", "spend"),
        rows=[
            {"dt": "2026-06-14", "spend": 100.0},
            {"dt": "2026-06-15", "spend": 50.0},
        ],
    )
    deps, wh, _, audit, _ = _build_deps(tmp_path, llm, adapter=adapter)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    req = AgentTurnRequest(
        session_id="sess-fast-1",
        question="查一下近两天每天的广告花费趋势",
        user_context=_sample_user_context(),
        mode="auto",
        current_instructions={"display.currency": "USD"},
    )
    streamed: list[AgentEvent] = [ev async for ev in orch.run_stream(req, trace_id="trace-fast-1")]
    types = [ev.event_type for ev in streamed]

    assert AgentEventType.MODE_SELECTED in types
    assert AgentEventType.SQL_EXECUTED in types
    assert AgentEventType.CHART_BLOCK in types
    assert AgentEventType.VERIFICATION_STATUS in types
    assert types[-1] is AgentEventType.FINAL_REPORT

    # SQL_EXECUTED and CHART_BLOCK arrive strictly BEFORE VERIFICATION_STATUS and FINAL_REPORT.
    sql_indices = [i for i, t in enumerate(types) if t is AgentEventType.SQL_EXECUTED]
    chart_idx = types.index(AgentEventType.CHART_BLOCK)
    verify_idx = types.index(AgentEventType.VERIFICATION_STATUS)
    final_idx = types.index(AgentEventType.FINAL_REPORT)
    assert len(sql_indices) == 2
    assert sql_indices[1] < chart_idx < verify_idx < final_idx

    # First SQL blocked_recoverable (yellow card), second allowed with RLS applied.
    assert streamed[sql_indices[0]].payload["decision"] == "blocked_recoverable"
    assert streamed[sql_indices[1]].payload["decision"] == "allowed"
    assert streamed[sql_indices[1]].payload["rls_applied"] is True
    assert streamed[sql_indices[1]].payload["obj_id"] == "obj_spend"
    assert streamed[sql_indices[1]].payload["row_count"] == 2
    assert len(wh.executed_sqls) == 1

    # Chart block carries pure-data spec and eligible_chart_types for 0ms switching.
    chart_payload = streamed[chart_idx].payload
    assert chart_payload["spec"]["chart_type"] == ChartType.LINE.value
    assert ChartType.BAR.value in chart_payload["eligible_chart_types"]
    assert ChartType.TABLE.value in chart_payload["eligible_chart_types"]

    # Fast mode: 0 Self-Judge calls, static prefix excludes run_python_sandbox and analysis SOPs.
    assert all(call.role is not ModelRole.JUDGE for call in llm.calls)
    static_prefix = llm.calls[0].messages[0]["content"]
    assert "run_python_sandbox" not in static_prefix
    assert "[analysis]" not in static_prefix
    assert "display.currency" in llm.calls[0].messages[1]["content"]

    # Audit trace and both SQL audit rows persisted.
    trace_row = await audit.get_trace("trace-fast-1")
    assert trace_row is not None
    assert trace_row.status == "ok"
    assert trace_row.mode == "fast"
    assert trace_row.metadata_json["grounding_passed"] is True
    assert trace_row.metadata_json["judge_status"] == "skipped"
    sql_audit_rows = await audit.list_sql_logs("trace-fast-1")
    assert len(sql_audit_rows) == 2
    assert sql_audit_rows[0].decision == "blocked"
    assert sql_audit_rows[0].block_gate == "recoverable"
    assert sql_audit_rows[1].decision == "allowed"
    assert sql_audit_rows[1].rls_rewritten is True


async def test_deep_hitl_outline_pause_approve_revise_cancel_and_auto_approve(
    tmp_path: Path,
) -> None:
    outline_v0 = json.dumps(
        {
            "objective": "分析美区投放 ROAS 波动原因",
            "planned_steps": ["查询每日 spend 与 revenue", "计算 ROAS 趋势"],
            "target_tables": ["analytics.fact_ads"],
            "target_metrics": ["roas"],
            "planned_charts": ["line"],
            "caveats": ["近3天归因未成熟"],
        },
        ensure_ascii=False,
    )
    outline_v1 = json.dumps(
        {
            "objective": "分析美区投放 ROAS 波动原因（含渠道拆分）",
            "planned_steps": ["按渠道拆分 spend 与 revenue", "核对出价策略事件"],
            "target_tables": ["analytics.fact_ads"],
            "target_metrics": ["roas"],
            "planned_charts": ["bar", "line"],
            "caveats": ["近3天归因未成熟"],
        },
        ensure_ascii=False,
    )

    # 1. Pause -> revise -> pause again -> approve (verify retrieve_context called ONCE total!)
    llm = ScriptedLlmRouter(
        {
            ModelRole.FAST: [
                _llm_text(ModelRole.FAST, outline_v0),
                _llm_text(ModelRole.FAST, outline_v1),
            ],
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "c1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend, SUM(revenue) AS revenue "
                                "FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' "
                                "GROUP BY channel"
                            ),
                            "obj_id": "obj_ch",
                        },
                    )
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "search 渠道花费 100.0、收入 250.0，social 渠道花费 50.0、收入 100.0。"
                    "提示：近3天归因未成熟，出价调整仅作为待核实线索。",
                ),
            ],
            ModelRole.JUDGE: [
                _llm_text(
                    ModelRole.JUDGE,
                    json.dumps({"passed": True, "summary": "审计通过", "findings": []}),
                )
            ],
        }
    )
    adapter = FakeWarehouseAdapter(
        columns=("channel", "spend", "revenue"),
        rows=[
            {"channel": "search", "spend": 100.0, "revenue": 250.0},
            {"channel": "social", "spend": 50.0, "revenue": 100.0},
        ],
    )
    deps, wh, ret, audit, _ = _build_deps(tmp_path / "deep1", llm, adapter=adapter)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    req = AgentTurnRequest(
        session_id="sess-deep-revise",
        question="为什么上周美区 ROAS 跌了？帮我出份分析报告",
        user_context=_sample_user_context(),
        mode="auto",
        auto_approve_outline=False,
    )
    paused1 = await orch.run(req, trace_id="trace-deep-1")
    assert paused1.status == "interrupted"
    assert paused1.mode == "deep"
    assert paused1.interrupt_payload is not None
    assert paused1.interrupt_payload["kind"] == "outline_approval"
    assert paused1.outline is not None
    assert paused1.outline.target_tables == ("analytics.fact_ads",)
    assert len(ret.retrieve_calls) == 1
    assert wh.executed_sqls == []

    # Invalid resume payload raises FailClosedError without corrupting session.
    with pytest.raises(FailClosedError) as bad_exc:
        await orch.resume(session_id="sess-deep-revise", resume_payload={"action": "bogus"})
    assert bad_exc.value.code == "INVALID_RESUME_PAYLOAD"

    # Revise -> regenerates outline incorporating feedback WITHOUT repeating retrieve_context!
    paused2 = await orch.resume(
        session_id="sess-deep-revise",
        resume_payload=OutlineDecision(action="revise", feedback="请增加渠道拆分"),
    )
    assert paused2.status == "interrupted"
    assert paused2.outline is not None
    assert "渠道拆分" in paused2.outline.objective
    assert len(ret.retrieve_calls) == 1  # Still 1! No duplicate retrieval!

    # Approve -> runs ReAct + 0-Token + Self-Judge, STILL without repeating initial retrieval.
    done = await orch.resume(
        session_id="sess-deep-revise",
        resume_payload={"action": "approve"},
    )
    assert done.status == "ok"
    assert done.grounding_passed is True
    assert done.judge_status == "passed"
    assert len(ret.retrieve_calls) == 1
    assert len(wh.executed_sqls) == 1
    trace_row = await audit.get_trace("trace-deep-1")
    assert trace_row is not None
    assert trace_row.status == "ok"

    # Resuming an already completed session fails closed.
    with pytest.raises(FailClosedError) as none_exc:
        await orch.resume(session_id="sess-deep-revise", resume_payload={"action": "approve"})
    assert none_exc.value.code == "NO_PENDING_INTERRUPT"

    # 2. Cancel path + non-JSON outline fallback
    llm_cancel = ScriptedLlmRouter({ModelRole.FAST: [_llm_text(ModelRole.FAST, "not valid json")]})
    deps_c, wh_c, _, audit_c, _ = _build_deps(tmp_path / "deep2", llm_cancel)
    orch_c = AgentOrchestrator(deps_c, checkpointer=InMemorySaver())
    p_cancel = await orch_c.run(
        AgentTurnRequest(
            session_id="sess-deep-cancel",
            question="深度分析一下美区投放原因",
            user_context=_sample_user_context(),
            mode="deep",
        ),
        trace_id="trace-cancel-1",
    )
    assert p_cancel.status == "interrupted"
    assert p_cancel.outline is not None
    assert p_cancel.outline.target_tables == ("analytics.fact_ads", "analytics.dim_channel")

    cancel_events = [
        ev
        async for ev in orch_c.resume_stream(
            session_id="sess-deep-cancel",
            resume_payload={"action": "cancel"},
        )
    ]
    assert len(cancel_events) == 1
    assert cancel_events[0].event_type is AgentEventType.FINAL_REPORT
    assert cancel_events[0].payload["status"] == "cancelled"
    assert cancel_events[0].payload["answer_text"]
    assert wh_c.executed_sqls == []
    cancel_trace = await audit_c.get_trace("trace-cancel-1")
    assert cancel_trace is not None and cancel_trace.status == "cancelled"

    # 3. Bounded outline revisions
    llm_rev_cap = ScriptedLlmRouter(
        {
            ModelRole.FAST: [
                _llm_text(ModelRole.FAST, outline_v0),
                _llm_text(ModelRole.FAST, outline_v1),
            ]
        }
    )
    deps_cap, _, _, _, _ = _build_deps(tmp_path / "deep_cap", llm_rev_cap)
    orch_cap = AgentOrchestrator(deps_cap, checkpointer=InMemorySaver(), max_outline_revisions=1)
    await orch_cap.run(
        AgentTurnRequest(
            session_id="sess-rev-cap",
            question="深度分析 ROAS 归因",
            user_context=_sample_user_context(),
            mode="deep",
        )
    )
    rev1 = await orch_cap.resume(
        session_id="sess-rev-cap", resume_payload={"action": "revise", "feedback": "加维度1"}
    )
    assert rev1.status == "interrupted"
    rev2 = await orch_cap.resume(
        session_id="sess-rev-cap", resume_payload={"action": "revise", "feedback": "加维度2"}
    )
    assert rev2.status == "refused"
    assert rev2.error_code == BRAKE_MAX_OUTLINE_REVISIONS

    # 4. auto_approve_outline=True skips interrupt cleanly
    llm_auto = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_v0)],
            ModelRole.REASONING: [
                _llm_text(ModelRole.REASONING, "已完成无需额外查询的口径说明，近3天归因未成熟。")
            ],
            ModelRole.JUDGE: [
                _llm_text(ModelRole.JUDGE, json.dumps({"passed": True, "findings": []}))
            ],
        }
    )
    deps_auto, _, _, _, _ = _build_deps(tmp_path / "deep3", llm_auto)
    orch_auto = AgentOrchestrator(deps_auto, checkpointer=InMemorySaver())
    auto_events = [
        ev
        async for ev in orch_auto.run_stream(
            AgentTurnRequest(
                session_id="sess-deep-auto",
                question="为什么 ROAS 跌了？出分析报告",
                user_context=_sample_user_context(),
                mode="deep",
                auto_approve_outline=True,
            )
        )
    ]
    assert all(ev.event_type is not AgentEventType.OUTLINE_INTERRUPT for ev in auto_events)
    assert auto_events[-1].event_type is AgentEventType.FINAL_REPORT
    assert auto_events[-1].payload["status"] == "ok"


async def test_ask_user_interrupt_and_resume_without_reexecuting_prior_tools(
    tmp_path: Path,
) -> None:
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("c0", "retrieve_context", {"query": "花费"})),
                # Emit BOTH SQL and ask_user in one assistant step to verify SQL is NOT re-run!
                _llm_tools(
                    (
                        "c1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' GROUP BY dt"
                            ),
                            "obj_id": "obj_pre",
                        },
                    ),
                    (
                        "c2",
                        "ask_user",
                        {
                            "question": "请问按哪个货币展示？",
                            "options": ["USD", "CNY"],
                            "reason": "展示币种未指定",
                        },
                    ),
                ),
                _llm_text(ModelRole.REASONING, "已按 USD 口径统计：合计花费 150.0。"),
            ]
        }
    )
    adapter = FakeWarehouseAdapter(
        columns=("dt", "spend"),
        rows=[{"dt": "2026-06-14", "spend": 100.0}, {"dt": "2026-06-15", "spend": 50.0}],
    )
    deps, wh, _, _, _ = _build_deps(tmp_path, llm, adapter=adapter)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    req = AgentTurnRequest(
        session_id="sess-ask-1",
        question="查近两天花费",
        user_context=_sample_user_context(),
        mode="fast",
    )
    pause_events = [ev async for ev in orch.run_stream(req)]
    assert any(ev.event_type is AgentEventType.ASK_USER_INTERRUPT for ev in pause_events)
    assert all(ev.event_type is not AgentEventType.FINAL_REPORT for ev in pause_events)
    assert len(wh.executed_sqls) == 1

    resume_events = [
        ev
        async for ev in orch.resume_stream(
            session_id="sess-ask-1",
            resume_payload=AskUserDecision(answer="USD"),
        )
    ]
    assert len(wh.executed_sqls) == 1  # Prior SQL NOT re-executed on resume!
    assert resume_events[-1].event_type is AgentEventType.FINAL_REPORT
    assert "150.0" in resume_events[-1].payload["answer_text"]

    # Verify user's answer reached the reasoning model as tool response for c2.
    last_call_msgs = llm.calls[-1].messages
    ask_reply = next(m for m in last_call_msgs if m.get("tool_call_id") == "c2")
    assert json.loads(ask_reply["content"]) == {"status": "answered", "answer": "USD"}

    # Cancelled ask_user path
    llm_cancel = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("c_ask", "ask_user", {"question": "确认区域？", "options": ["US"]}))
            ]
        }
    )
    deps2, _, _, _, _ = _build_deps(tmp_path / "ask2", llm_cancel)
    orch2 = AgentOrchestrator(deps2, checkpointer=InMemorySaver())
    p2 = await orch2.run(
        AgentTurnRequest(
            session_id="sess-ask-cancel",
            question="查花费",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert p2.status == "interrupted"
    ask_cancel_events = [
        ev
        async for ev in orch2.resume_stream(
            session_id="sess-ask-cancel",
            resume_payload=AskUserDecision(cancelled=True),
        )
    ]
    assert len(ask_cancel_events) == 1
    assert ask_cancel_events[0].event_type is AgentEventType.FINAL_REPORT
    assert ask_cancel_events[0].payload["status"] == "cancelled"
    assert ask_cancel_events[0].payload["answer_text"]


async def test_fail_closed_pii_sql_stops_immediately_with_zero_retries_and_audit(
    tmp_path: Path,
) -> None:
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("c_rc", "retrieve_context", {"query": "用户手机号和花费"})),
                _llm_tools(
                    (
                        "c_pii",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT user_phone, spend FROM analytics.fact_ads "
                                "WHERE dt = '2026-06-15'"
                            )
                        },
                    )
                ),
                # Must NEVER be reached!
                _llm_text(ModelRole.REASONING, "Should not execute after FailClosedError."),
            ]
        }
    )
    deps, wh, _, audit, _ = _build_deps(tmp_path, llm)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    res = await orch.run(
        AgentTurnRequest(
            session_id="sess-pii",
            question="导出用户手机号和花费",
            user_context=_sample_user_context(),
            mode="fast",
        ),
        trace_id="trace-pii-1",
    )
    assert res.status == "refused"
    assert res.error_code == "PII_COLUMN_FORBIDDEN"
    assert len(llm.calls) == 2  # retrieve_context + PII attempt; zero retries after FailClosed!
    assert wh.executed_sqls == []
    assert len(res.sql_logs) == 1
    assert res.sql_logs[0].decision == "blocked_fail_closed"

    sql_logs = await audit.list_sql_logs("trace-pii-1")
    assert len(sql_logs) == 1
    assert sql_logs[0].decision == "blocked"
    assert sql_logs[0].block_gate == "fail_closed"
    assert sql_logs[0].block_code == "PII_COLUMN_FORBIDDEN"
    assert sql_logs[0].rewritten_sql is None

    trace_row = await audit.get_trace("trace-pii-1")
    assert trace_row is not None
    assert trace_row.status == "refused"
    assert trace_row.error_code == "PII_COLUMN_FORBIDDEN"


async def test_unretrieved_granted_table_blocked_as_not_in_view(tmp_path: Path) -> None:
    """Critical #1 regression: granted-but-unretrieved table must never bypass Gate 2/3/4."""
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                # Directly query analytics.fact_ads WITHOUT retrieve_context (even though granted!)
                _llm_tools(
                    (
                        "u1",
                        "run_warehouse_sql",
                        {"sql": "SELECT SUM(spend) AS total_spend FROM analytics.fact_ads"},
                    )
                ),
                _llm_text(ModelRole.REASONING, "尚未检索表结构，无法直接查询未进入视图的表。"),
            ]
        }
    )
    deps, wh, _, audit, _ = _build_deps(tmp_path, llm)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    res = await orch.run(
        AgentTurnRequest(
            session_id="sess-not-in-view",
            question="查总花费",
            user_context=_sample_user_context(),
            mode="fast",
        ),
        trace_id="trace-not-in-view",
    )
    assert res.status == "ok"
    assert wh.executed_sqls == []  # Never executed unguarded SQL against warehouse!
    assert len(res.sql_logs) == 1
    assert res.sql_logs[0].decision == "blocked_recoverable"
    assert res.sql_logs[0].error_code == "NOT_IN_VIEW"
    sql_rows = await audit.list_sql_logs("trace-not-in-view")
    assert len(sql_rows) == 1
    assert sql_rows[0].decision == "blocked"
    assert sql_rows[0].block_code == "NOT_IN_VIEW"


async def test_hard_brakes_identical_calls_sql_retries_and_max_steps(tmp_path: Path) -> None:
    # 1. Identical repeated tool calls (interleaved A, B, A, B, A with reordered keys on A)
    llm_repeat = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("r1", "retrieve_context", {"query": "roas", "table_limit": 5})),
                _llm_tools(("r2", "retrieve_context", {"query": "spend", "table_limit": 5})),
                _llm_tools(("r3", "retrieve_context", {"table_limit": 5, "query": "roas"})),
                _llm_tools(("r4", "retrieve_context", {"query": "spend", "table_limit": 5})),
                _llm_tools(("r5", "retrieve_context", {"query": "roas", "table_limit": 5})),
            ]
        }
    )
    deps1, _, _, _, _ = _build_deps(tmp_path / "b1", llm_repeat)
    orch1 = AgentOrchestrator(deps1, checkpointer=InMemorySaver())
    res1 = await orch1.run(
        AgentTurnRequest(
            session_id="sess-brake-repeat",
            question="查 ROAS",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert res1.status == "refused"
    assert res1.error_code == BRAKE_MAX_IDENTICAL_CALLS
    assert res1.brake_reason is not None and BRAKE_MAX_IDENTICAL_CALLS in res1.brake_reason

    # 2. SQL retries exceeding policy.max_sql_retries (3) with distinct bad SQLs
    bad_sql_calls = [
        _llm_tools(
            (
                f"s{i}",
                "run_warehouse_sql",
                {"sql": f"SELECT dt, SUM(spend) AS s{i} FROM analytics.fact_ads GROUP BY dt"},
            )
        )
        for i in range(1, 5)
    ]
    llm_sql = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("rc", "retrieve_context", {"query": "spend"})),
                *bad_sql_calls,
            ]
        }
    )
    deps2, _, _, _, _ = _build_deps(tmp_path / "b2", llm_sql)
    orch2 = AgentOrchestrator(deps2, checkpointer=InMemorySaver())
    res2 = await orch2.run(
        AgentTurnRequest(
            session_id="sess-brake-sql",
            question="查花费",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert res2.status == "refused"
    assert res2.error_code == BRAKE_MAX_SQL_RETRIES
    assert res2.brake_reason is not None and BRAKE_MAX_SQL_RETRIES in res2.brake_reason
    assert "MISSING_PARTITION_FILTER" in res2.answer_text

    # 3. max_steps (FAST_POLICY.max_steps == 12) transitions to grounded summary
    step_calls = [
        _llm_tools(("st0", "retrieve_context", {"query": "spend"})),
        _llm_tools(
            (
                "st1",
                "run_warehouse_sql",
                {
                    "sql": (
                        "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                        "WHERE dt = '2026-06-14' GROUP BY dt"
                    ),
                    "obj_id": "obj_steps",
                },
            )
        ),
        *[
            _llm_tools((f"st{i}", "retrieve_context", {"query": f"distinct_query_{i}"}))
            for i in range(2, FAST_POLICY.max_steps + 2)
        ],
    ]
    llm_steps = ScriptedLlmRouter({ModelRole.REASONING: step_calls})
    adapter3 = FakeWarehouseAdapter(
        columns=("dt", "spend"), rows=[{"dt": "2026-06-14", "spend": 100.0}]
    )
    deps3, _, _, _, _ = _build_deps(tmp_path / "b3", llm_steps, adapter=adapter3)
    orch3 = AgentOrchestrator(deps3, checkpointer=InMemorySaver())
    res3 = await orch3.run(
        AgentTurnRequest(
            session_id="sess-brake-steps",
            question="查花费",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert len(llm_steps.calls) == FAST_POLICY.max_steps
    assert res3.status == "ok"
    assert res3.grounding_passed is True
    assert res3.brake_reason is not None and BRAKE_MAX_STEPS in res3.brake_reason
    assert "100" in res3.answer_text


async def test_zero_token_rewrite_and_fallback_withhold_unverified_prose_from_stream(
    tmp_path: Path,
) -> None:
    adapter = FakeWarehouseAdapter(
        columns=("dt", "spend"),
        rows=[{"dt": "2026-06-14", "spend": 100.0}, {"dt": "2026-06-15", "spend": 50.0}],
    )

    # Case A: Hallucinated 999.99 caught on draft, fixed on single rewrite; NEVER streamed!
    llm_fix = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("rc", "retrieve_context", {"query": "spend"})),
                _llm_tools(
                    (
                        "q1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' GROUP BY dt"
                            ),
                            "obj_id": "obj_g1",
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "总花费高达 999.99 美元。"),  # Hallucinated draft
                _llm_text(ModelRole.REASONING, "核对后两日合计花费为 150.0 美元。"),  # Rewrite
            ]
        }
    )
    deps_fix, _, _, _, _ = _build_deps(tmp_path / "g1", llm_fix, adapter=adapter)
    orch_fix = AgentOrchestrator(deps_fix, checkpointer=InMemorySaver())
    ev_fix = [
        ev
        async for ev in orch_fix.run_stream(
            AgentTurnRequest(
                session_id="sess-ground-fix",
                question="查两天花费",
                user_context=_sample_user_context(),
                mode="fast",
            )
        )
    ]
    assert all("999.99" not in json.dumps(ev.payload, ensure_ascii=False) for ev in ev_fix)
    verify_ev = next(ev for ev in ev_fix if ev.event_type is AgentEventType.VERIFICATION_STATUS)
    assert verify_ev.payload["grounding_passed"] is True
    assert verify_ev.payload["grounding_rewrite_count"] == 1
    assert verify_ev.payload["used_deterministic_fallback"] is False
    assert ev_fix[-1].event_type is AgentEventType.FINAL_REPORT
    assert "150.0" in ev_fix[-1].payload["answer_text"]

    # Case B: Both draft and rewrite hallucinate -> deterministic Parquet fallback summary.
    llm_fb = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(("rc", "retrieve_context", {"query": "spend"})),
                _llm_tools(
                    (
                        "q1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' GROUP BY dt"
                            ),
                            "obj_id": "obj_g2",
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "总花费 888.88 美元。"),
                _llm_text(ModelRole.REASONING, "修正后仍是 777.77 美元。"),
            ]
        }
    )
    deps_fb, _, _, _, _ = _build_deps(tmp_path / "g2", llm_fb, adapter=adapter)
    orch_fb = AgentOrchestrator(deps_fb, checkpointer=InMemorySaver())
    ev_fb = [
        ev
        async for ev in orch_fb.run_stream(
            AgentTurnRequest(
                session_id="sess-ground-fb",
                question="查两天花费",
                user_context=_sample_user_context(),
                mode="fast",
            )
        )
    ]
    final_fb = ev_fb[-1]
    assert final_fb.event_type is AgentEventType.FINAL_REPORT
    assert "888.88" not in final_fb.payload["answer_text"]
    assert "777.77" not in final_fb.payload["answer_text"]
    assert "100" in final_fb.payload["answer_text"]
    verify_fb = next(ev for ev in ev_fb if ev.event_type is AgentEventType.VERIFICATION_STATUS)
    assert verify_fb.payload["used_deterministic_fallback"] is True


async def test_deep_self_judge_causal_revision_and_single_risk_banner_on_outage(
    tmp_path: Path,
) -> None:
    outline_json = json.dumps(
        {
            "objective": "分析 ROAS 变化",
            "planned_steps": ["查询 spend 和 revenue"],
            "target_tables": ["analytics.fact_ads"],
            "target_metrics": ["roas"],
            "planned_charts": ["bar"],
            "caveats": ["近3天归因未成熟"],
        },
        ensure_ascii=False,
    )
    adapter = FakeWarehouseAdapter(
        columns=("channel", "spend", "revenue"),
        rows=[{"channel": "search", "spend": 100.0, "revenue": 250.0}],
    )

    # Case 1: Causal overclaim caught by isolated Self-Judge -> 1 revision -> passes.
    llm_rev = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_json)],
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "q1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend, SUM(revenue) AS revenue "
                                "FROM analytics.fact_ads WHERE dt = '2026-06-14' GROUP BY channel"
                            ),
                            "obj_id": "obj_j1",
                        },
                    ),
                    content="SECRET_MAIN_BRAIN_COT_TOKEN_DO_NOT_LEAK",
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "search 渠道花费 100.0、收入 250.0，根本原因确定是出价策略调整导致。",
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "search 渠道花费 100.0、收入 250.0。近3天归因未成熟；"
                    "出价策略调整在时间上重合，列为高嫌疑待核实线索。",
                ),
            ],
            ModelRole.JUDGE: [
                _llm_text(
                    ModelRole.JUDGE,
                    json.dumps(
                        {
                            "passed": False,
                            "summary": "存在无对照组证据的过度因果断定",
                            "findings": [
                                {
                                    "category": "causal_overclaim",
                                    "severity": "high",
                                    "description": "将出价策略调整断定为确定根因",
                                    "suggestion": "降级为高嫌疑待核实线索并补充归因延迟提示",
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                ),
                _llm_text(
                    ModelRole.JUDGE,
                    json.dumps({"passed": True, "summary": "修订后通过", "findings": []}),
                ),
            ],
        }
    )
    deps1, _, _, _, _ = _build_deps(tmp_path / "j1", llm_rev, adapter=adapter)
    orch1 = AgentOrchestrator(deps1, checkpointer=InMemorySaver())
    res1 = await orch1.run(
        AgentTurnRequest(
            session_id="sess-judge-rev",
            question="为什么 search 渠道 ROAS 变化了？出报告",
            user_context=_sample_user_context(),
            mode="deep",
            auto_approve_outline=True,
        )
    )
    assert res1.status == "ok"
    assert res1.judge_status == "revised_passed"
    assert res1.risk_banner is None
    assert "高嫌疑待核实线索" in res1.answer_text
    # Verify Self-Judge isolation: main-brain CoT token never leaked to Judge prompt!
    judge_calls = [c for c in llm_rev.calls if c.role is ModelRole.JUDGE]
    assert len(judge_calls) == 2
    assert all(
        "SECRET_MAIN_BRAIN_COT_TOKEN_DO_NOT_LEAK" not in json.dumps(c.messages, ensure_ascii=False)
        for c in judge_calls
    )

    # Case 2: Judge outage -> preserves 0-Token verified report & charts + SINGLE risk banner!
    llm_outage = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_json)],
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "q1",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend, SUM(revenue) AS revenue "
                                "FROM analytics.fact_ads WHERE dt = '2026-06-14' GROUP BY channel"
                            ),
                            "obj_id": "obj_j2",
                        },
                    )
                ),
                _llm_tools(
                    (
                        "ch1",
                        "render_report_block",
                        {
                            "obj_id": "obj_j2",
                            "chart_type": "bar",
                            "title": "Channel Spend",
                            "encodings": {"x": "channel", "y": ["spend"]},
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "search 渠道花费 100.0、收入 250.0。"),
            ],
            ModelRole.JUDGE: [RetryableTransientError("JUDGE_TIMEOUT", "Judge endpoint timed out")],
        }
    )
    deps2, _, _, audit2, _ = _build_deps(tmp_path / "j2", llm_outage, adapter=adapter)
    orch2 = AgentOrchestrator(deps2, checkpointer=InMemorySaver())
    res2 = await orch2.run(
        AgentTurnRequest(
            session_id="sess-judge-outage",
            question="深度分析 search 渠道表现",
            user_context=_sample_user_context(),
            mode="deep",
            auto_approve_outline=True,
        ),
        trace_id="trace-judge-outage",
    )
    assert res2.status == "ok"
    assert res2.grounding_passed is True
    assert res2.judge_status == "unavailable"
    assert res2.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in res2.risk_banner
    assert res2.answer_text.startswith(res2.risk_banner)
    # Must NOT double-prepend the banner!
    assert res2.answer_text.count(AUDIT_RISK_BANNER_TITLE) == 1
    assert len(res2.charts) == 1
    trace2 = await audit2.get_trace("trace-judge-outage")
    assert trace2 is not None
    assert trace2.metadata_json["judge_status"] == "unavailable"
    assert trace2.metadata_json["has_risk_banner"] is True


async def test_crash_orphaned_dangling_tool_calls_recovered_on_resumed_thread(
    tmp_path: Path,
) -> None:
    llm = ScriptedLlmRouter(
        {ModelRole.REASONING: [_llm_text(ModelRole.REASONING, "已恢复会话并继续回答您的问题。")]}
    )
    deps, _, _, _, _ = _build_deps(tmp_path, llm)
    saver = InMemorySaver()
    orch = AgentOrchestrator(deps, checkpointer=saver)

    # Seed checkpoint simulating crash mid-tool batch: call_1 answered, call_2 orphaned.
    config: Any = {"configurable": {"thread_id": "sess-crash-1"}}
    await orch.graph.aupdate_state(
        config,
        {
            "messages": [
                {"role": "user", "content": "之前的查询"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "retrieve_context", "arguments": "{}"},
                        },
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "run_warehouse_sql", "arguments": "{}"},
                        },
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "retrieve_context",
                    "content": '{"status":"ok"}',
                },
            ]
        },
    )

    res = await orch.run(
        AgentTurnRequest(
            session_id="sess-crash-1",
            question="继续刚才的分析",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    assert res.status == "ok"
    assert len(llm.calls) == 1
    sent_msgs = llm.calls[0].messages
    reconciled_reply = next(m for m in sent_msgs if m.get("tool_call_id") == "call_2")
    parsed_reply = json.loads(reconciled_reply["content"])
    assert parsed_reply["status"] == "interrupted"
    assert parsed_reply["code"] == INTERRUPTED_TOOL_CODE


async def test_multiturn_partial_dag_reuse_cross_day_staleness_and_60pct_compaction(
    tmp_path: Path,
) -> None:
    day1 = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    day2 = datetime(2026, 6, 16, 9, 0, tzinfo=UTC)

    adapter = FakeWarehouseAdapter(
        results_by_sql_substring={
            "dim_channel": (
                ("channel", "channel_group"),
                [
                    {"channel": "search", "channel_group": "paid_search"},
                    {"channel": "social", "channel_group": "paid_social"},
                ],
            ),
            "2026-06-15": (
                ("channel", "spend"),
                [{"channel": "search", "spend": 120.0}, {"channel": "social", "spend": 60.0}],
            ),
            "2026-06-14": (
                ("channel", "spend"),
                [{"channel": "search", "spend": 100.0}, {"channel": "social", "spend": 50.0}],
            ),
        }
    )

    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                # Turn 1: retrieve + query dim (obj_1) + query fact day14 (obj_2) + join (obj_3)
                _llm_tools(("t1_rc", "retrieve_context", {"query": "渠道花费"})),
                _llm_tools(
                    (
                        "t1_q1",
                        "run_warehouse_sql",
                        {
                            "sql": "SELECT channel, channel_group FROM analytics.dim_channel",
                            "obj_id": "obj_1",
                        },
                    ),
                    (
                        "t1_q2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt = '2026-06-14' GROUP BY channel"
                            ),
                            "obj_id": "obj_2",
                        },
                    ),
                ),
                _llm_tools(
                    (
                        "t1_duck",
                        "run_duckdb_sql",
                        {
                            "sql": (
                                "SELECT d.channel_group, SUM(f.spend) AS spend "
                                "FROM obj_2 f JOIN obj_1 d ON f.channel = d.channel "
                                "GROUP BY d.channel_group"
                            ),
                            "input_obj_ids": ["obj_1", "obj_2"],
                            "output_obj_id": "obj_3",
                        },
                    )
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "6月14日 paid_search 花费 100.0，paid_social 花费 50.0。",
                ),
                # Turn 2 (same day): replace ONLY obj_2 -> reuse obj_1 directly in DuckDB!
                _llm_tools(
                    (
                        "t2_q2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt = '2026-06-15' GROUP BY channel"
                            ),
                            "obj_id": "obj_2_v2",
                            "replaces_obj_id": "obj_2",
                        },
                    )
                ),
                _llm_tools(
                    (
                        "t2_duck",
                        "run_duckdb_sql",
                        {
                            "sql": (
                                "SELECT d.channel_group, SUM(f.spend) AS spend "
                                "FROM obj_2_v2 f JOIN obj_1 d ON f.channel = d.channel "
                                "GROUP BY d.channel_group"
                            ),
                            "input_obj_ids": ["obj_1", "obj_2_v2"],
                            "output_obj_id": "obj_3_v2",
                        },
                    )
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "6月15日 paid_search 花费 120.0，paid_social 花费 60.0。",
                ),
                # Turn 3 (Day 2): stale DuckDB read on obj_1 -> STALE_DATA_OBJECT, then re-query
                _llm_tools(
                    (
                        "t3_stale",
                        "run_duckdb_sql",
                        {
                            "sql": "SELECT * FROM obj_1",
                            "input_obj_ids": ["obj_1"],
                        },
                    )
                ),
                _llm_tools(
                    (
                        "t3_fresh",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt = '2026-06-15' GROUP BY channel"
                            ),
                            "obj_id": "obj_day2",
                        },
                    )
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "已跨天重查：search 花费 120.0，social 花费 60.0。",
                ),
            ]
        }
    )

    deps, wh, _, _, lineage = _build_deps(tmp_path / "dag", llm, adapter=adapter)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())
    session_id = "sess-dag-multiturn"

    # Turn 1 (Day 1)
    r1 = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="统计6月14日各渠道组花费",
            user_context=_sample_user_context(),
            mode="fast",
            reference_time=day1,
        )
    )
    assert r1.status == "ok"
    assert set(r1.active_obj_ids) == {"obj_1", "obj_2", "obj_3"}

    # Force recorded timestamps to day1 so Turn 3 cross-day check is deterministic.
    for rec in await lineage.list_session_objects(session_id):
        stale_meta = rec.meta.model_copy(update={"created_at": day1})
        await lineage.record_object(stale_meta, session_id=session_id, user_id="analyst-1")

    # Turn 2 (same day): replaces_obj_id="obj_2" marks obj_2 & obj_3 stale, keeps obj_1 active!
    r2 = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="把日期换成6月15日重算渠道组花费",
            user_context=_sample_user_context(),
            mode="fast",
            reference_time=day1 + timedelta(hours=1),
        )
    )
    assert r2.status == "ok"
    assert "obj_1" in r2.active_obj_ids
    assert "obj_2_v2" in r2.active_obj_ids
    assert "obj_3_v2" in r2.active_obj_ids
    assert "obj_2" not in r2.active_obj_ids
    assert "obj_3" not in r2.active_obj_ids
    # dim_channel was queried only ONCE (reused obj_1 on Turn 2)!
    assert sum("dim_channel" in sql.lower() for sql in wh.executed_sqls) == 1

    # Sync timestamps to day1 before Turn 3 cross-day check.
    for rec in await lineage.list_session_objects(session_id):
        if rec.status is LineageStatus.ACTIVE:
            await lineage.record_object(
                rec.meta.model_copy(update={"created_at": day1}),
                session_id=session_id,
                user_id="analyst-1",
            )

    # Turn 3 (Day 2): cross-day staleness blocks DuckDB on obj_1 with STALE_DATA_OBJECT.
    r3 = await orch.run(
        AgentTurnRequest(
            session_id=session_id,
            question="今天再核对一下渠道花费",
            user_context=_sample_user_context(),
            mode="fast",
            reference_time=day2,
        )
    )
    assert r3.status == "ok"
    assert r3.sql_logs[0].decision == "blocked_recoverable"
    assert r3.sql_logs[0].error_code == "STALE_DATA_OBJECT"
    assert r3.sql_logs[1].decision == "allowed"
    assert r3.active_obj_ids == ("obj_day2",)

    # 60% compaction test with tight max_context_tokens on multi-turn session.
    verbose_answer = "详细分析结果：" + ("数据说明内容 " * 120)
    llm_compact = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_text(ModelRole.REASONING, verbose_answer),
                _llm_text(ModelRole.REASONING, verbose_answer),
                _llm_text(ModelRole.REASONING, verbose_answer),
                _llm_text(ModelRole.REASONING, verbose_answer),
                _llm_text(ModelRole.REASONING, "压缩后继续正常回答。"),
            ],
            ModelRole.FAST: [
                _llm_text(
                    ModelRole.FAST,
                    "## Confirmed Constraints\n- US only\n"
                    "## Live DataObjects\n- none\n"
                    "## Verified Findings\n- Prior turns summarized\n"
                    "## Open Todos\n- Answer current turn",
                )
                for _ in range(4)
            ],
        }
    )
    deps_cmp, _, _, _, _ = _build_deps(tmp_path / "cmp", llm_compact)
    orch_cmp = AgentOrchestrator(deps_cmp, checkpointer=InMemorySaver())
    all_cmp_events: list[AgentEvent] = []
    for turn_idx in range(5):
        turn_evs = [
            ev
            async for ev in orch_cmp.run_stream(
                AgentTurnRequest(
                    session_id="sess-compact",
                    question=f"第{turn_idx + 1}轮查询花费说明",
                    user_context=_sample_user_context(),
                    mode="fast",
                    current_instructions={"display.currency": "USD"},
                    max_context_tokens=1500,
                )
            )
        ]
        all_cmp_events.extend(turn_evs)

    compaction_evs = [
        ev for ev in all_cmp_events if ev.event_type is AgentEventType.COMPACTION_APPLIED
    ]
    assert compaction_evs
    assert compaction_evs[0].payload["tier"] in ("observation_masking", "rolling_summary")
    state_snap = await orch_cmp.graph.aget_state({"configurable": {"thread_id": "sess-compact"}})
    assert state_snap.values["compaction_count"] >= 1
    assert state_snap.values["rolling_summary"]
    # Protected preferences/rules remain intact after compaction.
    last_reasoning_msgs = llm_compact.calls[-1].messages
    assert "Protected Working-Memory Board" in last_reasoning_msgs[1]["content"]
    assert "display.currency" in last_reasoning_msgs[1]["content"]


async def test_propose_memory_wired_in_turn_records_proposed_preference_id(tmp_path: Path) -> None:
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "p1",
                        "propose_memory",
                        {
                            "preference_key": "display.currency",
                            "preference_value": "USD",
                            "scope": PreferenceScope.USER.value,
                            "description": "Prefer USD display",
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "已为您创建币种显示偏好草稿，等待确认生效。"),
            ]
        }
    )
    deps, _, _, audit, _ = _build_deps(tmp_path, llm)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())
    res = await orch.run(
        AgentTurnRequest(
            session_id="sess-pref",
            question="以后帮我默认用美元展示金额",
            user_context=_sample_user_context(),
            mode="fast",
        ),
        trace_id="trace-pref-1",
    )
    assert res.status == "ok"
    assert len(res.proposed_preferences) == 1
    trace_row = await audit.get_trace("trace-pref-1")
    assert trace_row is not None
    assert trace_row.metadata_json["proposed_preferences"] == list(res.proposed_preferences)


async def test_edge_cases_llm_error_invalid_instructions_and_residual_judge_banner(
    tmp_path: Path,
) -> None:
    # 1. Reserved preference namespace in current_instructions fails closed cleanly.
    llm0 = ScriptedLlmRouter()
    deps0, _, _, audit0, _ = _build_deps(tmp_path / "e0", llm0)
    orch0 = AgentOrchestrator(deps0, checkpointer=InMemorySaver())
    res0 = await orch0.run(
        AgentTurnRequest(
            session_id="sess-bad-instr",
            question="查花费",
            user_context=_sample_user_context(),
            mode="fast",
            current_instructions={"metric.roas": "SUM(revenue)"},
        ),
        trace_id="trace-bad-instr",
    )
    assert res0.status == "refused"
    assert res0.error_code == "PREFERENCE_CANNOT_OVERRIDE_ENTERPRISE_METRIC"
    assert llm0.calls == []
    t0 = await audit0.get_trace("trace-bad-instr")
    assert t0 is not None and t0.status == "refused"

    # 2. Reasoning LLM transient error emits ERROR event and persists status="error" trace.
    llm_err = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                RetryableTransientError("LLM_TRANSIENT_ERROR", "Upstream 503 unavailable")
            ]
        }
    )
    deps_err, _, _, audit_err, _ = _build_deps(tmp_path / "e1", llm_err)
    orch_err = AgentOrchestrator(deps_err, checkpointer=InMemorySaver())
    err_events = [
        ev
        async for ev in orch_err.run_stream(
            AgentTurnRequest(
                session_id="sess-llm-err",
                question="查近7天花费",
                user_context=_sample_user_context(),
                mode="fast",
            ),
            trace_id="trace-llm-err",
        )
    ]
    assert any(ev.event_type is AgentEventType.ERROR for ev in err_events)
    assert all(ev.event_type is not AgentEventType.FINAL_REPORT for ev in err_events)
    t_err = await audit_err.get_trace("trace-llm-err")
    assert t_err is not None
    assert t_err.status == "error"
    assert t_err.error_code == "LLM_TRANSIENT_ERROR"

    # 3. Invalid ask_user resume payload fails closed with INVALID_RESUME_PAYLOAD.
    llm_ask = ScriptedLlmRouter(
        {ModelRole.REASONING: [_llm_tools(("a1", "ask_user", {"question": "请选择地区"}))]}
    )
    deps_ask, _, _, _, _ = _build_deps(tmp_path / "e2", llm_ask)
    orch_ask = AgentOrchestrator(deps_ask, checkpointer=InMemorySaver())
    await orch_ask.run(
        AgentTurnRequest(
            session_id="sess-bad-ask-resume",
            question="查花费",
            user_context=_sample_user_context(),
            mode="fast",
        )
    )
    with pytest.raises(FailClosedError) as ask_exc:
        await orch_ask.resume(
            session_id="sess-bad-ask-resume",
            resume_payload={"answer": "   ", "cancelled": False},
        )
    assert ask_exc.value.code == "INVALID_RESUME_PAYLOAD"

    # 4. Deep Self-Judge residual warning attaches single banner and records findings.
    bad_verdict = json.dumps(
        {
            "passed": False,
            "summary": "仍缺少归因成熟度说明",
            "findings": [
                {
                    "category": "caveat_omission",
                    "severity": "medium",
                    "description": "未说明近3天收入归因延迟",
                    "suggestion": "补充7日归因成熟度提示",
                }
            ],
        },
        ensure_ascii=False,
    )
    llm_res = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, "{}")],
            ModelRole.REASONING: [
                _llm_text(ModelRole.REASONING, "初稿结论。"),
                _llm_text(ModelRole.REASONING, "修订后结论。"),
            ],
            ModelRole.JUDGE: [
                _llm_text(ModelRole.JUDGE, bad_verdict),
                _llm_text(ModelRole.JUDGE, bad_verdict),
            ],
        }
    )
    deps_res, _, _, audit_res, _ = _build_deps(tmp_path / "e3", llm_res)
    orch_res = AgentOrchestrator(deps_res, checkpointer=InMemorySaver())
    res_warn = await orch_res.run(
        AgentTurnRequest(
            session_id="sess-judge-residual",
            question="深度分析一下花费趋势",
            user_context=_sample_user_context(),
            mode="deep",
            auto_approve_outline=True,
        ),
        trace_id="trace-judge-residual",
    )
    assert res_warn.status == "ok"
    assert res_warn.judge_status == "residual_warning"
    assert res_warn.risk_banner is not None
    assert res_warn.answer_text.startswith(res_warn.risk_banner)
    assert res_warn.answer_text.count(AUDIT_RISK_BANNER_TITLE) == 1
    t_res = await audit_res.get_trace("trace-judge-residual")
    assert t_res is not None
    assert t_res.metadata_json["judge_status"] == "residual_warning"
    assert t_res.metadata_json["judge_findings"] == ["未说明近3天收入归因延迟"]


async def test_multiturn_deep_to_fast_resets_loaded_skills_and_compaction_counters(
    tmp_path: Path,
) -> None:
    """Medium #2 regression: Deep -> Fast must not leak analysis SOPs or compaction counters."""
    llm = ScriptedLlmRouter(
        {
            ModelRole.FAST: [
                _llm_text(ModelRole.FAST, "{}"),
                _llm_text(
                    ModelRole.FAST,
                    "## Confirmed Constraints\n- none\n"
                    "## Live DataObjects\n- none\n"
                    "## Verified Findings\n- Turn 1 summarized\n"
                    "## Open Todos\n- none",
                ),
            ],
            ModelRole.REASONING: [
                # Turn 1 (Deep): load analysis SOP skill and return long answer
                _llm_tools(("s1", "load_skill", {"skill_key": "anomaly_attribution_sop"})),
                _llm_text(ModelRole.REASONING, "深度归因结论：" + ("分析细节 " * 140)),
                # Turn 2 (Fast) on same session_id
                _llm_text(ModelRole.REASONING, "快速模式简要结论。"),
            ],
            ModelRole.JUDGE: [
                _llm_text(ModelRole.JUDGE, json.dumps({"passed": True, "findings": []}))
            ],
        }
    )
    deps, _, _, audit, _ = _build_deps(tmp_path, llm)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    r1 = await orch.run(
        AgentTurnRequest(
            session_id="sess-deep-to-fast",
            question="为什么上周 ROAS 波动？出深度分析",
            user_context=_sample_user_context(),
            mode="deep",
            auto_approve_outline=True,
        ),
        trace_id="trace-d2f-1",
    )
    assert r1.status == "ok"
    # Verify Turn 1 Deep step 2 actually saw anomaly_attribution_sop in Segment 2.
    deep_reasoning_calls = [c for c in llm.calls if c.role is ModelRole.REASONING]
    assert "anomaly_attribution_sop" in deep_reasoning_calls[1].messages[1]["content"]

    # Manually simulate prior compaction counter on checkpoint to verify Turn 2 resets it cleanly.
    await orch.graph.aupdate_state(
        {"configurable": {"thread_id": "sess-deep-to-fast"}},
        {"compaction_count": 3, "last_compaction_tier": "rolling_summary"},
    )

    r2 = await orch.run(
        AgentTurnRequest(
            session_id="sess-deep-to-fast",
            question="快速看下今日花费",
            user_context=_sample_user_context(),
            mode="fast",
            max_context_tokens=128_000,
        ),
        trace_id="trace-d2f-2",
    )
    assert r2.status == "ok"
    fast_working_board = llm.calls[-1].messages[1]["content"]
    assert "anomaly_attribution_sop" not in fast_working_board
    assert "Loaded Skills" not in fast_working_board

    t2 = await audit.get_trace("trace-d2f-2")
    assert t2 is not None
    assert t2.metadata_json["compaction_count"] == 0
    assert t2.metadata_json["last_compaction_tier"] is None


async def test_local_turn_staleness_cascades_downstream_dag_without_lineage_manager(
    tmp_path: Path,
) -> None:
    """Medium #3 regression: _apply_local_turn_staleness cascades across upstream_ids."""
    from datapilot.agent.state import ProtectedWorkingMemory
    from datapilot.core.contracts import ColumnMeta, DataObjectMeta

    yesterday = datetime(2026, 6, 15, 23, 55, tzinfo=UTC)
    today_early = datetime(2026, 6, 16, 0, 5, tzinfo=UTC)
    today_now = datetime(2026, 6, 16, 0, 10, tzinfo=UTC)

    col = ColumnMeta(
        name="spend", data_type=LogicalDataType.NUMERIC, additivity=Additivity.ADDITIVE
    )
    obj_1 = DataObjectMeta(
        obj_id="obj_1",
        source_kind="warehouse",
        upstream_ids=(),
        parquet_uri=str(tmp_path / "obj_1.parquet"),
        columns=(col,),
        row_count=1,
        created_at=yesterday,
    )
    obj_2 = DataObjectMeta(
        obj_id="obj_2",
        source_kind="duckdb",
        upstream_ids=("obj_1",),
        parquet_uri=str(tmp_path / "obj_2.parquet"),
        columns=(col,),
        row_count=1,
        created_at=today_early,
    )
    obj_3 = DataObjectMeta(
        obj_id="obj_3",
        source_kind="duckdb",
        upstream_ids=("obj_2",),
        parquet_uri=str(tmp_path / "obj_3.parquet"),
        columns=(col,),
        row_count=1,
        created_at=today_early + timedelta(minutes=1),
    )

    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "d1",
                        "run_duckdb_sql",
                        {"sql": "SELECT * FROM obj_2", "input_obj_ids": ["obj_2"]},
                    ),
                    (
                        "d2",
                        "run_duckdb_sql",
                        {"sql": "SELECT * FROM obj_3", "input_obj_ids": ["obj_3"]},
                    ),
                ),
                _llm_text(ModelRole.REASONING, "上游数据已跨天失效，需要重新查询。"),
            ]
        }
    )
    deps, _, _, _, _ = _build_deps(tmp_path / "local_stale", llm)
    deps.lineage_manager = None
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    seeded_wm = ProtectedWorkingMemory(
        data_objects=(obj_1, obj_2, obj_3),
        lineage_statuses={
            "obj_1": LineageStatus.ACTIVE,
            "obj_2": LineageStatus.ACTIVE,
            "obj_3": LineageStatus.ACTIVE,
        },
    )
    await orch.graph.aupdate_state(
        {"configurable": {"thread_id": "sess-local-cascade"}},
        {"working_memory": seeded_wm.to_state_dict()},
    )

    res = await orch.run(
        AgentTurnRequest(
            session_id="sess-local-cascade",
            question="继续复用昨日汇总",
            user_context=_sample_user_context(),
            mode="fast",
            reference_time=today_now,
        )
    )
    assert res.status == "ok"
    assert res.active_obj_ids == ()
    assert len(res.sql_logs) == 2
    assert all(log.error_code == "STALE_DATA_OBJECT" for log in res.sql_logs)

    snap = await orch.graph.aget_state({"configurable": {"thread_id": "sess-local-cascade"}})
    wm_after = ProtectedWorkingMemory.from_state_dict(snap.values["working_memory"])
    assert wm_after.lineage_statuses == {
        "obj_1": LineageStatus.STALE,
        "obj_2": LineageStatus.STALE,
        "obj_3": LineageStatus.STALE,
    }
    assert wm_after.lineage_stale_reasons == {
        "obj_1": "cross_day",
        "obj_2": "upstream_stale:obj_1",
        "obj_3": "upstream_stale:obj_2",
    }


async def test_turn2_retains_two_part_fqn_visible_table_with_short_name_grant(
    tmp_path: Path,
) -> None:
    """#80 Low #2 regression: Turn 2 keeps retrieved 2-part FQN when grant key is short name."""
    short_grant_user = UserContext(
        user_id="analyst-short",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "fact_ads": TableGrant(
                allowed_columns=frozenset({"dt", "channel", "spend", "revenue", "country"}),
                row_filters=(RowFilter(column="country", op="eq", values=("US",)),),
            )
        },
    )
    llm = ScriptedLlmRouter(
        {
            ModelRole.REASONING: [
                # Turn 1: retrieve analytics.fact_ads -> authorized via short key 'fact_ads'
                _llm_tools(("c1", "retrieve_context", {"query": "花费"})),
                _llm_text(ModelRole.REASONING, "第一轮已完成语义检索。"),
                # Turn 2: query analytics.fact_ads directly (still retained in visible_tables)
                _llm_tools(
                    (
                        "c2",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT dt, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt = '2026-06-14' GROUP BY dt"
                            ),
                            "obj_id": "obj_short_grant",
                        },
                    )
                ),
                _llm_text(ModelRole.REASONING, "6月14日花费为 100.0。"),
            ]
        }
    )
    adapter = FakeWarehouseAdapter(
        columns=("dt", "spend"),
        rows=[{"dt": "2026-06-14", "spend": 100.0}],
    )
    deps, wh, _, _, _ = _build_deps(tmp_path / "short_grant", llm, adapter=adapter)
    orch = AgentOrchestrator(deps, checkpointer=InMemorySaver())

    r1 = await orch.run(
        AgentTurnRequest(
            session_id="sess-short-grant",
            question="先检索花费表结构",
            user_context=short_grant_user,
            mode="fast",
        )
    )
    assert r1.status == "ok"

    r2 = await orch.run(
        AgentTurnRequest(
            session_id="sess-short-grant",
            question="查6月14日花费",
            user_context=short_grant_user,
            mode="fast",
        )
    )
    assert r2.status == "ok"
    assert len(wh.executed_sqls) == 1
    assert r2.sql_logs[0].decision == "allowed"
    turn2_working_board = llm.calls[2].messages[1]["content"]
    assert "analytics.fact_ads" in turn2_working_board


async def test_resume_enforces_fresh_user_context_rls_and_table_revocation(
    tmp_path: Path,
) -> None:
    """[H1] Resuming a HITL turn must apply fresh UserContext RLS and scrub revoked tables."""
    outline_json = json.dumps(
        {
            "objective": "分析广告花费波动原因",
            "planned_steps": ["查询广告花费并核对归因"],
            "target_tables": ["analytics.fact_ads", "analytics.dim_channel"],
            "target_metrics": ["roas"],
            "planned_charts": ["bar"],
            "caveats": ["近3天归因未成熟"],
        },
        ensure_ascii=False,
    )

    # Part 1: Narrow RLS from country='US' -> country='UK' between outline_interrupt and resume.
    llm_rls = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_json)],
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "c_sql",
                        "run_warehouse_sql",
                        {
                            "sql": (
                                "SELECT channel, SUM(spend) AS spend FROM analytics.fact_ads "
                                "WHERE dt >= '2026-06-14' AND dt <= '2026-06-15' GROUP BY channel"
                            ),
                            "obj_id": "obj_uk",
                        },
                    )
                ),
                _llm_text(
                    ModelRole.REASONING,
                    "UK 渠道 search 花费 88.5。提示：近3天归因未成熟，出价调整仅作待核实线索。",
                ),
            ],
            ModelRole.JUDGE: [
                _llm_text(ModelRole.JUDGE, json.dumps({"passed": True, "findings": []}))
            ],
        }
    )
    wh_rls = FakeWarehouseAdapter(
        columns=("channel", "spend"),
        rows=[{"channel": "search", "spend": 88.5}],
    )
    deps_rls, _, _, audit_rls, _ = _build_deps(tmp_path / "h1_rls", llm_rls, adapter=wh_rls)
    orch_rls = AgentOrchestrator(deps_rls, checkpointer=InMemorySaver())

    us_ctx = _sample_user_context()
    paused = await orch_rls.run(
        AgentTurnRequest(
            session_id="sess-h1-rls",
            question="为什么上周 ROAS 跌了？帮我出份分析报告",
            user_context=us_ctx,
            mode="deep",
            auto_approve_outline=False,
        ),
        trace_id="trace-h1-rls",
    )
    assert paused.status == "interrupted"
    assert wh_rls.executed_sqls == []

    uk_ctx = UserContext(
        user_id=us_ctx.user_id,
        dept_id="growth_eu",
        roles=us_ctx.roles,
        table_grants={
            "analytics.fact_ads": TableGrant(
                allowed_columns=frozenset({"dt", "channel", "spend", "revenue", "country"}),
                pii_columns=frozenset({"phone"}),
                row_filters=(RowFilter(column="country", op="eq", values=("UK",)),),
            ),
        },
    )
    resumed = await orch_rls.resume(
        session_id="sess-h1-rls",
        resume_payload=OutlineDecision(action="approve"),
        user_context=uk_ctx,
    )
    assert resumed.status == "ok"
    assert len(wh_rls.executed_sqls) == 1
    executed_sql = wh_rls.executed_sqls[0]
    assert "'UK'" in executed_sql
    assert "'US'" not in executed_sql

    # Revoked analytics.dim_channel must be scrubbed from resumed working board prompt.
    reasoning_prompt = llm_rls.calls[1].messages[1]["content"]
    assert "analytics.dim_channel" not in reasoning_prompt
    trace_row = await audit_rls.get_trace("trace-h1-rls")
    assert trace_row is not None
    assert trace_row.dept_id == "growth_eu"

    # Part 2: Revoking a table entirely between interrupt and resume fails closed on SQL attempt.
    llm_revoke = ScriptedLlmRouter(
        {
            ModelRole.FAST: [_llm_text(ModelRole.FAST, outline_json)],
            ModelRole.REASONING: [
                _llm_tools(
                    (
                        "c_revoked",
                        "run_warehouse_sql",
                        {
                            "sql": "SELECT channel FROM analytics.dim_channel LIMIT 5",
                            "obj_id": "obj_revoked",
                        },
                    )
                ),
            ],
        }
    )
    wh_revoke = FakeWarehouseAdapter(columns=("channel",), rows=[{"channel": "search"}])
    deps_rev, _, _, _, _ = _build_deps(tmp_path / "h1_rev", llm_revoke, adapter=wh_revoke)
    orch_rev = AgentOrchestrator(deps_rev, checkpointer=InMemorySaver())

    paused_rev = await orch_rev.run(
        AgentTurnRequest(
            session_id="sess-h1-revoke",
            question="为什么上周 ROAS 跌了？帮我出份分析报告",
            user_context=us_ctx,
            mode="deep",
            auto_approve_outline=False,
        )
    )
    assert paused_rev.status == "interrupted"

    revoked_events = [
        ev
        async for ev in orch_rev.resume_stream(
            session_id="sess-h1-revoke",
            resume_payload=OutlineDecision(action="approve"),
            user_context=uk_ctx,
        )
    ]
    assert wh_revoke.executed_sqls == []
    assert revoked_events[-1].event_type is AgentEventType.FINAL_REPORT
    assert revoked_events[-1].payload["status"] == "refused"
    assert revoked_events[-1].payload["error_code"] == "TABLE_ACCESS_DENIED"
