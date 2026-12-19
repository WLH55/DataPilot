"""Offline unit tests for crash reconciliation, hard brakes, PromptComposer, and compaction."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from datapilot.agent.brakes import (
    BRAKE_MAX_CONSECUTIVE_INVALID_ARGS,
    BRAKE_MAX_CONSECUTIVE_REPEATS,
    BRAKE_MAX_IDENTICAL_CALLS,
    BRAKE_MAX_SQL_RETRIES,
    BRAKE_MAX_STEPS,
    BRAKE_MAX_TOOL_ERRORS,
    canonicalize_tool_signature,
    evaluate_sql_retry_brake,
    evaluate_step_brake,
    evaluate_tool_call_brake,
    evaluate_tool_error_brake,
)
from datapilot.agent.context import MASKED_TOOL_PREFIX, ContextCompactor
from datapilot.agent.prompt import (
    PREFERENCE_FENCE_END,
    PREFERENCE_FENCE_START,
    ROLLING_SUMMARY_HEADER,
    PromptComposer,
)
from datapilot.agent.reconcile import (
    INTERRUPTED_TOOL_CODE,
    INTERRUPTED_TOOL_CONTENT,
    reconcile_dangling_tool_calls,
)
from datapilot.agent.state import ProtectedWorkingMemory
from datapilot.core.contracts import (
    Additivity,
    ChartType,
    ColumnMeta,
    DataObjectMeta,
    LogicalDataType,
)
from datapilot.core.errors import RecoverableToolError, RetryableTransientError
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY, HarnessPolicy
from datapilot.core.security import RowFilter
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage
from datapilot.llm.tokens import TokenCounter
from datapilot.memory.models import (
    LineageStatus,
    PreferenceSourceLevel,
    ResolvedPreference,
)
from datapilot.semantic.models import (
    BusinessEvent,
    BusinessRule,
    CertifiedFewShot,
    ColumnCatalogEntry,
    MetricRoute,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)
from datapilot.semantic.skills import ChartTemplateConfig, SkillDefinition, SkillKind

STANDARD_ACTIVE_TOOLS: tuple[str, ...] = (
    "retrieve_context",
    "load_skill",
    "run_warehouse_sql",
    "run_duckdb_sql",
    "render_report_block",
    "ask_user",
    "propose_memory",
)


class FakeFastLlmRouter:
    """Offline fake LlmRouter recording calls and returning deterministic summaries."""

    def __init__(self, response_text: str = "", *, error: Exception | None = None) -> None:
        self._response_text = response_text
        self._error = error
        self.calls: list[dict[str, Any]] = []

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
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        self.calls.append(
            {
                "role": role,
                "messages": normalized,
                "tools": tools,
                "response_format": response_format,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
        )
        if self._error is not None:
            raise self._error
        return ChatCompletionResult(
            role=role,
            model="fake-fast-model",
            content=self._response_text,
            prompt_tokens=120,
            completion_tokens=45,
            total_tokens=165,
            latency_ms=1.0,
            finish_reason="stop",
        )


def _sample_skill_catalog() -> tuple[SkillDefinition, ...]:
    chart_skill = SkillDefinition(
        id="builtin:chart:trend_line",
        skill_key="trend_line",
        kind=SkillKind.CHART,
        name="Trend Line",
        description="Clean daily trend chart template",
        content_markdown="Use for daily time-series metrics.",
        chart_config=ChartTemplateConfig(chart_type=ChartType.LINE),
    )
    analysis_skill = SkillDefinition(
        id="builtin:analysis:root_cause_sop",
        skill_key="root_cause_sop",
        kind=SkillKind.ANALYSIS,
        name="Root Cause Analysis SOP",
        description="Structured multi-dimensional decomposition workflow",
        content_markdown="# Root Cause SOP\n1. Verify scope.\n2. Decompose variance.",
    )
    inactive_skill = SkillDefinition(
        id="builtin:chart:deprecated_bar",
        skill_key="deprecated_bar",
        kind=SkillKind.CHART,
        name="Deprecated Bar",
        description="Should never appear",
        chart_config=ChartTemplateConfig(chart_type=ChartType.BAR),
        is_active=False,
    )
    return (analysis_skill, chart_skill, inactive_skill)


def _sample_working_memory() -> ProtectedWorkingMemory:
    now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    table = TableCatalogEntry(
        dialect="mysql",
        table_fqn="analytics.daily_metrics",
        table_role="fact",
        description="Daily aggregated performance facts",
        partition_column="dt",
        max_partition_span_days=90,
        required_filters=(RowFilter(column="is_deleted", op="eq", values=(0,)),),
        columns=(
            ColumnCatalogEntry(
                column_name="dt",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
            ),
            ColumnCatalogEntry(
                column_name="region",
                data_type="varchar",
                logical_type=LogicalDataType.DIMENSION,
                is_primary_key=True,
            ),
            ColumnCatalogEntry(
                column_name="revenue",
                data_type="decimal",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
            ColumnCatalogEntry(
                column_name="user_email",
                data_type="varchar",
                logical_type=LogicalDataType.DIMENSION,
                is_pii=True,
            ),
        ),
    )
    metric = SemanticMetric(
        name="net_margin_ratio",
        display_name="Net Margin Ratio",
        description="Net profit divided by total revenue",
        expression="SUM(net_profit) / NULLIF(SUM(revenue), 0)",
        additivity=Additivity.NON_ADDITIVE,
        unit="ratio",
        required_dimensions=("dt",),
        default_filters=(RowFilter(column="status", op="in", values=("settled", "confirmed")),),
        status="certified",
        routes=(
            MetricRoute(
                table_fqn="analytics.monthly_summary",
                priority=2,
                expression="SUM(net_profit) / NULLIF(SUM(revenue), 0)",
                grain=("month",),
            ),
            MetricRoute(
                table_fqn="analytics.daily_metrics",
                priority=1,
                expression="SUM(net_profit) / NULLIF(SUM(revenue), 0)",
                grain=("dt", "region"),
                notes="Primary daily grain",
            ),
        ),
    )
    term = SemanticTerm(
        name="active_region",
        display_name="Active Region",
        description="Region with live transactions in period",
        related_tables=("analytics.daily_metrics",),
    )
    rule = BusinessRule(
        rule_key="lag_caveat_01",
        name="Settlement Lag Caveat",
        rule_body="Recent periods may be incomplete until settlement finalizes.",
        applies_to_tables=("analytics.daily_metrics",),
        applies_to_metrics=("net_margin_ratio",),
        severity="warning",
    )
    event = BusinessEvent(
        event_key="evt_pricing_change",
        title="Pricing Tier Update",
        description="Tier pricing adjusted across selected regions.",
        start_time=datetime(2026, 5, 20, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 5, 25, 0, 0, tzinfo=UTC),
        affected_metrics=("net_margin_ratio",),
    )
    anchor = ValueAnchor(
        table_fqn="analytics.daily_metrics",
        column_name="region",
        raw_value="NA",
        display_label="North America",
    )
    fewshot = CertifiedFewShot(
        question="Show daily revenue by region",
        sql="SELECT dt, region, SUM(revenue) FROM analytics.daily_metrics GROUP BY dt, region",
        dialect="mysql",
    )
    active_obj = DataObjectMeta(
        obj_id="obj_1",
        source_kind="warehouse",
        parquet_uri="/tmp/obj_1.parquet",
        columns=(
            ColumnMeta(name="dt", data_type=LogicalDataType.TEMPORAL),
            ColumnMeta(
                name="revenue",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
        ),
        row_count=30,
        created_at=now,
    )
    stale_obj = DataObjectMeta(
        obj_id="obj_2",
        source_kind="duckdb",
        upstream_ids=("obj_1",),
        parquet_uri="/tmp/obj_2.parquet",
        columns=(
            ColumnMeta(
                name="ratio",
                data_type=LogicalDataType.NUMERIC,
                additivity=Additivity.NON_ADDITIVE,
            ),
        ),
        row_count=10,
        created_at=now,
    )
    pref = ResolvedPreference(
        preference_key="display.currency_format",
        preference_value="compact",
        source_level=PreferenceSourceLevel.USER,
        description="Compact number formatting for charts",
    )
    return ProtectedWorkingMemory(
        tables=(table,),
        visible_tables=("analytics.daily_metrics",),
        terms=(term,),
        metrics=(metric,),
        rules=(rule,),
        events=(event,),
        value_anchors=(anchor,),
        fewshots=(fewshot,),
        catalog_directory=("analytics.daily_metrics: Daily performance facts",),
        active_preferences=(pref,),
        data_objects=(active_obj, stale_obj),
        lineage_statuses={"obj_1": LineageStatus.ACTIVE, "obj_2": LineageStatus.STALE},
        lineage_stale_reasons={"obj_2": "upstream obj_1 replaced"},
        missing_entities=("unmapped_kpi",),
        semantic_version="v3",
    )


# ---------------------------------------------------------------------------
# Task 2.1: reconcile_dangling_tool_calls()
# ---------------------------------------------------------------------------


def test_reconcile_clean_and_empty_histories_return_non_mutating_copies() -> None:
    assert reconcile_dangling_tool_calls([]) == []

    original: list[dict[str, Any]] = [
        {"role": "user", "content": "Check totals"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "run_warehouse_sql"}},
                {"id": "call_2", "type": "function", "function": {"name": "retrieve_context"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "run_warehouse_sql", "content": "{}"},
        {"role": "tool", "tool_call_id": "call_2", "name": "retrieve_context", "content": "{}"},
        {"role": "assistant", "content": "Done."},
    ]
    snapshot = copy.deepcopy(original)
    reconciled = reconcile_dangling_tool_calls(original)

    assert reconciled == snapshot
    reconciled[1]["tool_calls"][0]["id"] = "mutated"
    assert original == snapshot


def test_reconcile_partial_and_full_dangling_tool_calls_preserve_openai_order() -> None:
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "First question"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "retrieve_context"}},
                {"id": "call_2", "type": "function", "function": {"name": "run_warehouse_sql"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "retrieve_context", "content": "ok"},
        {"role": "user", "content": "Resumed follow-up"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_3", "name": "run_duckdb_sql"},
                {"id": "call_4"},
                {"id": "call_3", "name": "run_duckdb_sql"},  # duplicate id ignored
            ],
        },
    ]

    reconciled = reconcile_dangling_tool_calls(history)

    assert [msg["role"] for msg in reconciled] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
        "assistant",
        "tool",
        "tool",
    ]
    # call_2 inserted directly after call_1 and BEFORE the next user message
    synth_2 = reconciled[3]
    assert synth_2 == {
        "role": "tool",
        "tool_call_id": "call_2",
        "name": "run_warehouse_sql",
        "content": INTERRUPTED_TOOL_CONTENT,
    }
    payload = json.loads(synth_2["content"])
    assert payload["status"] == "interrupted"
    assert payload["code"] == INTERRUPTED_TOOL_CODE

    # call_3 and call_4 inserted in order after second assistant turn without duplicating call_3
    assert reconciled[6]["tool_call_id"] == "call_3"
    assert reconciled[6]["name"] == "run_duckdb_sql"
    assert reconciled[7]["tool_call_id"] == "call_4"
    assert reconciled[7]["name"] == "unknown"

    # Reconciling again is strictly idempotent
    assert reconcile_dangling_tool_calls(reconciled) == reconciled


def test_reconcile_skips_corrupted_non_mapping_entries_without_crashing() -> None:
    corrupted: list[Any] = [
        None,
        "corrupted_entry",
        {"role": "user", "content": "Hello"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "retrieve_context"}},
                {"id": "call_2", "type": "function", "function": {"name": "run_warehouse_sql"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "retrieve_context", "content": "ok"},
        12345,
        {"role": "assistant", "content": "Recovered."},
    ]

    reconciled = reconcile_dangling_tool_calls(corrupted)
    assert [msg["role"] for msg in reconciled] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "assistant",
    ]
    assert reconciled[3]["tool_call_id"] == "call_2"
    assert reconciled[3]["content"] == INTERRUPTED_TOOL_CONTENT


# ---------------------------------------------------------------------------
# Task 2.2: External pure-function hard brakes
# ---------------------------------------------------------------------------


def test_canonicalize_tool_signature_normalizes_keys_whitespace_and_invalid_json() -> None:
    sig_dict = canonicalize_tool_signature(
        "run_warehouse_sql", {"sql": "SELECT 1", "nested": {"b": 2, "a": 1}}
    )
    sig_str = canonicalize_tool_signature(
        " run_warehouse_sql ",
        '{\n  "nested": { "a": 1, "b": 2 },\n  "sql": "SELECT 1"\n}',
    )
    assert sig_dict == sig_str
    assert canonicalize_tool_signature("ask_user", "") == canonicalize_tool_signature(
        "ask_user", " { } "
    )

    bad_a = canonicalize_tool_signature("run_warehouse_sql", "{bad   json")
    bad_b = canonicalize_tool_signature("run_warehouse_sql", "{bad\n\tjson")
    assert bad_a == bad_b

    with pytest.raises(ValueError, match="tool_name"):
        canonicalize_tool_signature("   ", {})


def test_step_and_sql_retry_hard_brakes() -> None:
    step_ok = evaluate_step_brake(FAST_POLICY, step_count=FAST_POLICY.max_steps - 1)
    assert not step_ok.tripped
    assert step_ok.state_patch == {"step_count": FAST_POLICY.max_steps}

    step_tripped = evaluate_step_brake(FAST_POLICY, step_count=FAST_POLICY.max_steps)
    assert step_tripped.tripped
    assert step_tripped.code == BRAKE_MAX_STEPS
    assert step_tripped.reason is not None
    assert BRAKE_MAX_STEPS in step_tripped.state_patch["brake_reason"]

    deep_ok = evaluate_step_brake(DEEP_POLICY, step_count=24)
    assert not deep_ok.tripped
    assert evaluate_step_brake(DEEP_POLICY, step_count=25).code == BRAKE_MAX_STEPS

    # SQL retries: 1..3 allowed, 4th trips; success resets counter
    retries = 0
    for expected in (1, 2, 3):
        res = evaluate_sql_retry_brake(FAST_POLICY, sql_retry_count=retries)
        assert not res.tripped
        retries = res.state_patch["sql_retry_count"]
        assert retries == expected

    tripped_sql = evaluate_sql_retry_brake(FAST_POLICY, sql_retry_count=retries)
    assert tripped_sql.tripped
    assert tripped_sql.code == BRAKE_MAX_SQL_RETRIES

    reset_sql = evaluate_sql_retry_brake(FAST_POLICY, sql_retry_count=2, succeeded=True)
    assert not reset_sql.tripped
    assert reset_sql.state_patch == {"sql_retry_count": 0}


def test_identical_calls_and_consecutive_repeats_hard_brakes() -> None:
    counts: dict[str, int] = {}
    last_sig: str | None = None
    consecutive = 0

    # Consecutive repeats with key-order/whitespace variants trip MAX_CONSECUTIVE_REPEATS
    # even under default FAST_POLICY & DEEP_POLICY (where both caps equal 2).
    variants: tuple[str | dict[str, Any], ...] = (
        {"b": 2, "a": 1},
        '{"a": 1, "b": 2}',
        '{\n  "b": 2,\n  "a": 1\n}',
    )
    for default_policy in (FAST_POLICY, DEEP_POLICY):
        counts = {}
        last_sig = None
        consecutive = 0
        results = []
        for args in variants:
            snapshot = dict(counts)
            res = evaluate_tool_call_brake(
                default_policy,
                tool_name="run_warehouse_sql",
                arguments=args,
                call_signature_counts=counts,
                last_call_signature=last_sig,
                consecutive_repeat_count=consecutive,
            )
            assert counts == snapshot  # pure non-mutating
            results.append(res)
            counts = res.state_patch["call_signature_counts"]
            last_sig = res.state_patch["last_call_signature"]
            consecutive = res.state_patch["consecutive_repeat_count"]

        assert [r.tripped for r in results] == [False, False, True]
        assert results[2].code == BRAKE_MAX_CONSECUTIVE_REPEATS

    # Interleaved calls (A -> B -> A -> B -> A) still trip max_identical_calls while consecutive=1
    counts = {}
    last_sig = None
    consecutive = 0
    interleaved = [
        ("retrieve_context", {"q": "a"}),
        ("retrieve_context", {"q": "b"}),
        ("retrieve_context", {"q": "a"}),
        ("retrieve_context", {"q": "b"}),
        ("retrieve_context", {"q": "a"}),
    ]
    last_res = None
    for name, args in interleaved:
        last_res = evaluate_tool_call_brake(
            FAST_POLICY,
            tool_name=name,
            arguments=args,
            call_signature_counts=counts,
            last_call_signature=last_sig,
            consecutive_repeat_count=consecutive,
        )
        counts = last_res.state_patch["call_signature_counts"]
        last_sig = last_res.state_patch["last_call_signature"]
        consecutive = last_res.state_patch["consecutive_repeat_count"]
    assert last_res is not None and last_res.tripped
    assert last_res.code == BRAKE_MAX_IDENTICAL_CALLS
    assert consecutive == 1

    # Policy with max_identical_calls > max_consecutive_repeats trips MAX_CONSECUTIVE_REPEATS
    repeat_policy = HarnessPolicy(
        mode="fast",
        max_steps=12,
        max_identical_calls=5,
        max_consecutive_repeats=2,
        allow_sandbox=False,
        require_outline_approval=False,
        enable_self_judge=False,
    )
    counts, last_sig, consecutive = {}, None, 0
    for _ in range(3):
        last_res = evaluate_tool_call_brake(
            repeat_policy,
            tool_name="load_skill",
            arguments={"skill_key": "trend_line"},
            call_signature_counts=counts,
            last_call_signature=last_sig,
            consecutive_repeat_count=consecutive,
        )
        counts = last_res.state_patch["call_signature_counts"]
        last_sig = last_res.state_patch["last_call_signature"]
        consecutive = last_res.state_patch["consecutive_repeat_count"]
    assert last_res is not None and last_res.tripped
    assert last_res.code == BRAKE_MAX_CONSECUTIVE_REPEATS


def test_tool_error_and_consecutive_invalid_args_hard_brakes() -> None:
    # 3 consecutive invalid args trips MAX_CONSECUTIVE_INVALID_ARGS_EXCEEDED
    errs, inv = 0, 0
    r1 = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=errs, consecutive_invalid_args=inv, is_invalid_args=True
    )
    errs, inv = r1.state_patch["tool_error_count"], r1.state_patch["consecutive_invalid_args"]
    r2 = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=errs, consecutive_invalid_args=inv, is_invalid_args=True
    )
    errs, inv = r2.state_patch["tool_error_count"], r2.state_patch["consecutive_invalid_args"]
    r3 = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=errs, consecutive_invalid_args=inv, is_invalid_args=True
    )
    assert not r1.tripped and not r2.tripped
    assert r3.tripped and r3.code == BRAKE_MAX_CONSECUTIVE_INVALID_ARGS

    # Success resets consecutive_invalid_args without clearing cumulative tool_error_count
    ok = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=2, consecutive_invalid_args=2, had_error=False
    )
    assert not ok.tripped
    assert ok.state_patch == {"tool_error_count": 2, "consecutive_invalid_args": 0}

    # Cumulative non-invalid errors trip MAX_TOOL_ERRORS_EXCEEDED on 4th total error
    r_third = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=2, consecutive_invalid_args=0, is_invalid_args=False
    )
    assert not r_third.tripped
    r_fourth = evaluate_tool_error_brake(
        FAST_POLICY, tool_error_count=3, consecutive_invalid_args=0, is_invalid_args=False
    )
    assert r_fourth.tripped and r_fourth.code == BRAKE_MAX_TOOL_ERRORS


# ---------------------------------------------------------------------------
# Task 2.3: PromptComposer 3-segment KV-cache prefix & protected working board
# ---------------------------------------------------------------------------


def test_prompt_composer_static_prefix_stability_and_pruning() -> None:
    composer = PromptComposer()
    catalog = _sample_skill_catalog()
    wm_turn1 = ProtectedWorkingMemory()
    wm_turn2 = _sample_working_memory()

    # Fast mode: no run_python_sandbox, no analysis SOP catalog, all 12 ChartType values present
    prompt_t1 = composer.compose(
        FAST_POLICY,
        wm_turn1,
        [{"role": "user", "content": "Turn 1"}],
        active_tools=STANDARD_ACTIVE_TOOLS,
        skill_catalog=catalog,
    )
    prompt_t2 = composer.compose(
        FAST_POLICY,
        wm_turn2,
        [{"role": "user", "content": "Turn 1"}, {"role": "assistant", "content": "Reply 1"}],
        active_tools=tuple(reversed(STANDARD_ACTIVE_TOOLS)),
        skill_catalog=tuple(reversed(catalog)),
        rolling_summary="## Confirmed Constraints\n- Region NA",
    )

    static_t1 = prompt_t1.static_prefix_message["content"]
    static_t2 = prompt_t2.static_prefix_message["content"]
    assert static_t1 == static_t2  # Byte-identical KV-cache prefix across turns & input order
    assert "run_python_sandbox" not in static_t1
    assert "root_cause_sop" not in static_t1
    assert "deprecated_bar" not in static_t1
    assert "trend_line" in static_t1
    for chart_type in ChartType:
        assert chart_type.value in static_t1

    # Strict 3-segment ordering invariants
    assert prompt_t2.protected_messages == (
        prompt_t2.static_prefix_message,
        prompt_t2.working_memory_message,
    )
    assert prompt_t2.all_messages == (*prompt_t2.protected_messages, *prompt_t2.history_messages)
    assert prompt_t2.history_messages[0]["content"].startswith(ROLLING_SUMMARY_HEADER)

    # Deep mode includes analysis SOP skills; enabling run_python_sandbox emits its rule
    deep_prompt = composer.compose(
        DEEP_POLICY,
        wm_turn1,
        [],
        active_tools=(*STANDARD_ACTIVE_TOOLS, "run_python_sandbox"),
        skill_catalog=catalog,
    )
    deep_static = deep_prompt.static_prefix_message["content"]
    assert "root_cause_sop" in deep_static
    assert "run_python_sandbox" in deep_static

    # Pruning inactive tools omits their instructions and omits skill catalog if load_skill inactive
    minimal_prompt = composer.compose(
        FAST_POLICY,
        wm_turn1,
        [],
        active_tools=("retrieve_context", "run_warehouse_sql"),
        skill_catalog=catalog,
    )
    minimal_static = minimal_prompt.static_prefix_message["content"]
    assert "retrieve_context" in minimal_static
    assert "run_warehouse_sql" in minimal_static
    for inactive in (
        "load_skill",
        "run_duckdb_sql",
        "render_report_block",
        "ask_user",
        "propose_memory",
        "run_python_sandbox",
        "trend_line",
    ):
        assert inactive not in minimal_static


def test_prompt_composer_working_memory_board_and_preference_scope_fence() -> None:
    composer = PromptComposer()
    wm = _sample_working_memory()
    skills = _sample_skill_catalog()

    # Supports both Sequence[SkillDefinition] and dict[str, dict[str, Any]] from AgentGraphState
    loaded_dict = {skills[0].skill_key: skills[0].model_dump(mode="json")}
    prompt_from_dict = composer.compose(
        DEEP_POLICY,
        wm,
        [{"role": "user", "content": "Analyze margin"}],
        active_tools=STANDARD_ACTIVE_TOOLS,
        loaded_skills=loaded_dict,
    )
    prompt_from_seq = composer.compose(
        DEEP_POLICY,
        wm,
        [{"role": "user", "content": "Analyze margin"}],
        active_tools=STANDARD_ACTIVE_TOOLS,
        loaded_skills=(skills[0],),
    )
    assert prompt_from_dict.working_memory_message == prompt_from_seq.working_memory_message

    board = prompt_from_dict.working_memory_message["content"]
    assert "semantic_version=v3" in board
    assert "unmapped_kpi" in board
    assert "analytics.daily_metrics" in board
    assert "user_email(varchar,FORBIDDEN)" in board
    assert "net_margin_ratio" in board
    assert "p1 -> `analytics.daily_metrics`" in board
    assert "p2 -> `analytics.monthly_summary`" in board
    assert board.index("p1 -> `analytics.daily_metrics`") < board.index(
        "p2 -> `analytics.monthly_summary`"
    )
    assert "lag_caveat_01" in board
    assert "evt_pricing_change" in board
    assert "analytics.daily_metrics.region" in board
    assert "root_cause_sop" in board
    assert "`obj_1` [status=active, source=warehouse, rows=30" in board
    assert "`obj_2` [status=stale, source=duckdb, rows=10, upstreams=obj_1]" in board
    assert "upstream obj_1 replaced" in board

    # Scope-fenced active preferences with explicit anti-override declaration
    assert PREFERENCE_FENCE_START in board
    assert PREFERENCE_FENCE_END in board
    fence_body = board.split(PREFERENCE_FENCE_START, 1)[1].split(PREFERENCE_FENCE_END, 1)[0]
    assert "MUST NOT override" in fence_body
    assert "display.currency_format" in fence_body


def test_prompt_composer_filters_analysis_loaded_skills_in_fast_mode() -> None:
    composer = PromptComposer()
    wm = ProtectedWorkingMemory()
    analysis_skill, chart_skill, _ = _sample_skill_catalog()

    # Mix of analysis SOP + chart skill (both dict & SkillDefinition forms)
    loaded_dict = {
        analysis_skill.skill_key: analysis_skill.model_dump(mode="json"),
        chart_skill.skill_key: chart_skill.model_dump(mode="json"),
    }
    fast_prompt = composer.compose(
        FAST_POLICY,
        wm,
        [{"role": "user", "content": "Quick check"}],
        active_tools=STANDARD_ACTIVE_TOOLS,
        loaded_skills=loaded_dict,
    )
    fast_board = fast_prompt.working_memory_message["content"]
    assert "root_cause_sop" not in fast_board
    assert "Root Cause SOP" not in fast_board
    assert "trend_line" in fast_board

    # Only analysis SOP present under FAST_POLICY -> omit Loaded Skills section entirely
    fast_only_analysis = composer.compose(
        FAST_POLICY,
        wm,
        [],
        active_tools=STANDARD_ACTIVE_TOOLS,
        loaded_skills=(analysis_skill,),
    )
    assert "### Loaded Skills" not in fast_only_analysis.working_memory_message["content"]
    assert "root_cause_sop" not in fast_only_analysis.working_memory_message["content"]

    # DEEP_POLICY retains both analysis SOP and chart skill
    deep_prompt = composer.compose(
        DEEP_POLICY,
        wm,
        [],
        active_tools=STANDARD_ACTIVE_TOOLS,
        loaded_skills=loaded_dict,
    )
    deep_board = deep_prompt.working_memory_message["content"]
    assert "root_cause_sop" in deep_board
    assert "trend_line" in deep_board


# ---------------------------------------------------------------------------
# Task 2.4: ContextCompactor 60% three-tier compaction
# ---------------------------------------------------------------------------


def _make_turn(
    turn_idx: int,
    *,
    tool_name: str = "run_warehouse_sql",
    tool_payload: str | None = None,
    user_extra: str = "",
    assistant_extra: str = "",
) -> list[dict[str, Any]]:
    call_id = f"call_{turn_idx}"
    content = (
        tool_payload
        if tool_payload is not None
        else json.dumps(
            {
                "status": "ok",
                "obj_id": f"obj_{turn_idx}",
                "row_count": 40 + turn_idx,
                "columns": ["dt", "region", "revenue"],
                "preview": " | ".join(f"row_{r}_value_{turn_idx}" for r in range(60)),
            },
            ensure_ascii=False,
        )
    )
    return [
        {"role": "user", "content": f"Question {turn_idx}. {user_extra}".strip()},
        {
            "role": "assistant",
            "content": f"Calling {tool_name} for turn {turn_idx}.",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": f'{{"turn": {turn_idx}}}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "name": tool_name, "content": content},
        {"role": "assistant", "content": f"Answer {turn_idx}. {assistant_extra}".strip()},
    ]


async def test_compactor_no_op_below_threshold_and_raises_if_protected_exceeds_window() -> None:
    counter = TokenCounter()
    compactor = ContextCompactor(token_counter=counter)
    protected = [{"role": "system", "content": "Protected rules and metrics."}]
    history = [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}]

    result = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=10_000,
    )
    assert not result.compacted
    assert result.tier == "none"
    assert list(result.history_messages) == history
    assert result.masked_message_count == 0
    assert result.summarized_message_count == 0

    with pytest.raises(RecoverableToolError) as exc_info:
        await compactor.compact(
            protected_messages=protected,
            history_messages=history,
            max_context_tokens=5,
        )
    assert exc_info.value.code == "PROTECTED_CONTEXT_EXCEEDS_WINDOW"


async def test_compactor_tier2_zero_token_observation_masking_suffices() -> None:
    counter = TokenCounter()
    compactor = ContextCompactor(token_counter=counter, recent_turns_to_keep=3)
    router = FakeFastLlmRouter("SHOULD NOT BE CALLED")

    composer = PromptComposer()
    wm = _sample_working_memory()
    composed = composer.compose(
        FAST_POLICY,
        wm,
        [],
        active_tools=STANDARD_ACTIVE_TOOLS,
    )
    protected = composed.protected_messages

    # Build 5 turns: turns 1-2 have verbose tool outputs; turns 3-5 are the recent 3 turns.
    retrieve_blob = json.dumps(
        {
            "tables": ["t1", "t2", "t3"],
            "metrics": ["m1", "m2"],
            "rules": ["r1"],
            "raw_dump": "verbose semantic context " * 120,
        },
        ensure_ascii=False,
    )
    sql_error_blob = json.dumps(
        {
            "status": "error",
            "error_code": "MISSING_PARTITION_PREDICATE",
            "message": "Partition column dt must appear as bare predicate in top-level AND. " * 25,
        },
        ensure_ascii=False,
    )
    plain_text_blob = "obj_plain_99 FAILED_GUARDRAIL_CHECK " + ("raw preview row data " * 80)

    history: list[dict[str, Any]] = [
        *_make_turn(1, tool_name="retrieve_context", tool_payload=retrieve_blob),
        *_make_turn(2, tool_name="run_warehouse_sql", tool_payload=sql_error_blob),
        *_make_turn(3, tool_name="run_duckdb_sql", tool_payload=plain_text_blob),
        *_make_turn(4),
        *_make_turn(5),
        *_make_turn(6),
    ]
    protected_tokens = counter.count_messages(protected)
    history_tokens = counter.count_messages(history)
    # Pick a window so initial utilization is ~75% (>=60%) and post-masking drops well below 60%
    max_tokens = int((protected_tokens + history_tokens) / 0.75)

    result = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=max_tokens,
        llm_router=router,
    )

    assert result.compacted is True
    assert result.tier == "observation_masking"
    assert result.masked_message_count == 3
    assert result.summarized_message_count == 0
    assert result.budget_before.should_fold is True
    assert result.budget_after.should_fold is False
    assert router.calls == []  # Zero LLM calls for Tier 2

    # Verify masked tool messages in turns 1-3 are single-line anchors keeping key metadata
    tool_msgs = [m for m in result.history_messages if m["role"] == "tool"]
    assert len(tool_msgs) == 6
    for masked_msg in tool_msgs[:3]:
        assert masked_msg["content"].startswith(MASKED_TOOL_PREFIX)
        assert "\n" not in masked_msg["content"]
    assert "tables=3" in tool_msgs[0]["content"]
    assert "metrics=2" in tool_msgs[0]["content"]
    assert "code=MISSING_PARTITION_PREDICATE" in tool_msgs[1]["content"]
    assert "obj_plain_99" in tool_msgs[2]["content"]

    # Last 3 turns (turns 4, 5, 6 = 12 messages) stay 100% verbatim
    assert list(result.history_messages[-12:]) == history[-12:]

    # Re-running compaction on already-masked messages does not double-mask
    second = await compactor.compact(
        protected_messages=protected,
        history_messages=result.history_messages,
        max_context_tokens=max_tokens,
        llm_router=router,
    )
    assert not second.compacted
    assert second.tier == "none"


async def test_compactor_tier3_fast_model_rolling_summary_preserves_protected_and_recent() -> None:
    counter = TokenCounter()
    compactor = ContextCompactor(token_counter=counter, recent_turns_to_keep=3)
    expected_memo = (
        "## Confirmed Constraints\n- Region NA only\n\n"
        "## Live DataObjects\n- obj_1 (dt, region, revenue)\n\n"
        "## Verified Findings\n- Revenue grew 12%\n\n"
        "## Open Todos\n- Break down by channel"
    )
    router = FakeFastLlmRouter(expected_memo)

    composer = PromptComposer()
    wm = _sample_working_memory()
    protected = composer.compose(
        DEEP_POLICY,
        wm,
        [],
        active_tools=STANDARD_ACTIVE_TOOLS,
    ).protected_messages

    # Make prose in turns 1-2 very verbose so even after Tier 2 masking utilization stays >= 60%
    verbose_prose = "Detailed historical discussion about prior dimensional slices. " * 60
    history: list[dict[str, Any]] = [
        *_make_turn(1, user_extra=verbose_prose, assistant_extra=verbose_prose),
        *_make_turn(2, user_extra=verbose_prose, assistant_extra=verbose_prose),
        *_make_turn(3, tool_payload='{"status":"ok","obj_id":"obj_3","row_count":5}'),
        *_make_turn(4, tool_payload='{"status":"ok","obj_id":"obj_4","row_count":6}'),
        *_make_turn(5, tool_payload='{"status":"ok","obj_id":"obj_5","row_count":7}'),
    ]
    protected_tokens = counter.count_messages(protected)
    recent_tokens = counter.count_messages(history[-12:])
    # Window large enough to hold protected + recent + compact summary comfortably below 60%,
    # while protected + full verbose turns 1-2 stays well above 60% even after Tier 2 masking.
    max_tokens = int((protected_tokens + recent_tokens + 200) / 0.45)

    prior_summary = "## Confirmed Constraints\n- Prior constraint"
    result = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=max_tokens,
        rolling_summary=prior_summary,
        llm_router=router,
    )

    assert result.compacted is True
    assert result.tier == "rolling_summary"
    assert result.masked_message_count == 2
    assert result.summarized_message_count == 8  # turns 1 and 2 dropped
    assert result.rolling_summary == expected_memo
    assert result.prompt_tokens_used == 120
    assert result.completion_tokens_used == 45
    assert result.budget_after.should_fold is False

    # Exactly 1 call to ModelRole.FAST with 4 required memo sections and prior summary merged
    assert len(router.calls) == 1
    assert router.calls[0]["role"] is ModelRole.FAST
    sys_prompt = router.calls[0]["messages"][0]["content"]
    user_prompt = router.calls[0]["messages"][1]["content"]
    for heading in (
        "## Confirmed Constraints",
        "## Live DataObjects",
        "## Verified Findings",
        "## Open Todos",
    ):
        assert heading in sys_prompt
    assert "Prior constraint" in user_prompt

    # Only recent 3 turns remain verbatim; protected board survives untouched when recomposed
    assert list(result.history_messages) == history[-12:]
    recomposed = composer.compose(
        DEEP_POLICY,
        wm,
        result.history_messages,
        active_tools=STANDARD_ACTIVE_TOOLS,
        rolling_summary=result.rolling_summary,
    )
    board_text = recomposed.working_memory_message["content"]
    assert "lag_caveat_01" in board_text
    assert "net_margin_ratio" in board_text
    assert "display.currency_format" in board_text
    assert "`obj_1`" in board_text


async def test_compactor_single_turn_react_preserves_order_and_pins_active_user() -> None:
    counter = TokenCounter()
    compactor = ContextCompactor(token_counter=counter, recent_turns_to_keep=3)

    # Single user prompt followed by 5 ReAct tool steps (Deep-mode single-turn trajectory)
    history: list[dict[str, Any]] = [{"role": "user", "content": "Deep analysis question"}]
    for step in range(1, 6):
        call_id = f"step_call_{step}"
        payload = json.dumps(
            {
                "status": "ok",
                "obj_id": f"obj_{step}",
                "row_count": step * 10,
                "columns": ["dt", "revenue"],
                "preview": f"step_{step}_preview " * 80,
            },
            ensure_ascii=False,
        )
        history.extend(
            [
                {
                    "role": "assistant",
                    "content": f"Step {step} reasoning. " + ("detail " * 40),
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "run_warehouse_sql", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": "run_warehouse_sql",
                    "content": payload,
                },
            ]
        )

    protected = [{"role": "system", "content": "Protected system context."}]
    # Tier 2 only (no llm_router): verify chronological order stays intact (u1 at index 0)
    t2_only = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=600,
        llm_router=None,
    )
    assert t2_only.tier == "observation_masking"
    assert t2_only.history_messages[0]["role"] == "user"
    assert t2_only.history_messages[0]["content"] == "Deep analysis question"
    assert t2_only.history_messages[1]["role"] == "assistant"
    assert t2_only.history_messages[2]["content"].startswith(MASKED_TOOL_PREFIX)
    assert t2_only.history_messages[4]["content"].startswith(MASKED_TOOL_PREFIX)
    # Last 3 ReAct steps (6 messages) stay verbatim
    assert list(t2_only.history_messages[-6:]) == history[-6:]

    # Tier 3 with FakeFastLlmRouter: pins active user message at index 0 + keeps last 3 steps
    router = FakeFastLlmRouter(
        "## Confirmed Constraints\n- Deep scope\n"
        "## Live DataObjects\n- obj_1, obj_2\n"
        "## Verified Findings\n- Initial checks complete\n"
        "## Open Todos\n- Finish steps 3-5"
    )
    t3 = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=1_200,
        llm_router=router,
    )
    assert t3.tier == "rolling_summary"
    assert t3.summarized_message_count == 4  # steps 1 and 2 (2 assistant + 2 tool) dropped
    assert t3.history_messages[0] == {"role": "user", "content": "Deep analysis question"}
    assert list(t3.history_messages[1:]) == history[-6:]


async def test_compactor_handles_empty_fast_summary_and_short_history() -> None:
    compactor = ContextCompactor(recent_turns_to_keep=3)
    protected = [{"role": "system", "content": "Protected."}]

    # Short history (<= 3 recent turns) cannot drop recent turns even if over budget
    short_history = [
        {"role": "user", "content": "Very long question " * 120},
        {"role": "assistant", "content": "Very long answer " * 120},
    ]
    short_res = await compactor.compact(
        protected_messages=protected,
        history_messages=short_history,
        max_context_tokens=300,
        llm_router=FakeFastLlmRouter("## Confirmed Constraints\n- unused"),
    )
    assert not short_res.compacted
    assert short_res.tier == "none"
    assert list(short_res.history_messages) == short_history

    # Empty FAST model response fails safe without dropping older turns
    history = [
        *_make_turn(1, user_extra="word " * 120),
        *_make_turn(2, user_extra="word " * 120),
        *_make_turn(3, tool_payload='{"status":"ok"}'),
        *_make_turn(4, tool_payload='{"status":"ok"}'),
        *_make_turn(5, tool_payload='{"status":"ok"}'),
    ]
    blank_router = FakeFastLlmRouter("   ")
    res = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=500,
        llm_router=blank_router,
    )
    assert len(blank_router.calls) == 1
    assert res.tier == "observation_masking"
    assert res.summarized_message_count == 0
    assert len(res.history_messages) == len(history)


async def test_compactor_tier3_errors_degrade_gracefully_to_tier2() -> None:
    compactor = ContextCompactor(recent_turns_to_keep=3)
    protected = [{"role": "system", "content": "Protected."}]
    history = [
        *_make_turn(1, user_extra="word " * 120),
        *_make_turn(2, user_extra="word " * 120),
        *_make_turn(3, tool_payload='{"status":"ok"}'),
        *_make_turn(4, tool_payload='{"status":"ok"}'),
        *_make_turn(5, tool_payload='{"status":"ok"}'),
    ]

    # 1. TimeoutError when Tier 2 masked older tool outputs -> degrades to observation_masking
    timeout_router = FakeFastLlmRouter(error=TimeoutError("fast model timed out"))
    res_timeout = await compactor.compact(
        protected_messages=protected,
        history_messages=history,
        max_context_tokens=500,
        rolling_summary="prior summary",
        llm_router=timeout_router,
    )
    assert len(timeout_router.calls) == 1
    assert res_timeout.compacted is True
    assert res_timeout.tier == "observation_masking"
    assert res_timeout.masked_message_count == 2
    assert res_timeout.summarized_message_count == 0
    assert res_timeout.rolling_summary == "prior summary"
    assert len(res_timeout.history_messages) == len(history)
    assert list(res_timeout.history_messages[-12:]) == history[-12:]

    # 2. DataPilotError when Tier 2 had nothing left to mask -> degrades cleanly to tier="none"
    api_err_router = FakeFastLlmRouter(
        error=RetryableTransientError("LLM_TRANSIENT_ERROR", "upstream 503")
    )
    res_already_masked = await compactor.compact(
        protected_messages=protected,
        history_messages=res_timeout.history_messages,
        max_context_tokens=500,
        rolling_summary="prior summary",
        llm_router=api_err_router,
    )
    assert len(api_err_router.calls) == 1
    assert res_already_masked.compacted is False
    assert res_already_masked.tier == "none"
    assert res_already_masked.masked_message_count == 0
    assert res_already_masked.summarized_message_count == 0
    assert res_already_masked.rolling_summary == "prior summary"
