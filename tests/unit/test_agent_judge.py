"""Offline unit tests for Layer 3 dual quality gates (0-Token grounding + Deep Self-Judge)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from datapilot.agent.judge import (
    AUDIT_RISK_BANNER_TITLE,
    SelfJudgeFinding,
    VerificationPipeline,
    build_isolated_judge_messages,
    format_audit_risk_banner,
)
from datapilot.agent.state import ProtectedWorkingMemory
from datapilot.core.contracts import Additivity, DataObjectMeta
from datapilot.core.errors import FailClosedError, RetryableTransientError
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY
from datapilot.data.executor import DataExecutor
from datapilot.data.post_gates import build_dual_output
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage
from datapilot.memory.models import LineageStatus, PreferenceSourceLevel, ResolvedPreference
from datapilot.semantic.models import BusinessEvent, BusinessRule, CertifiedFewShot


@dataclass(frozen=True, slots=True)
class RecordedCall:
    role: ModelRole
    messages: list[dict[str, Any]]
    response_format: dict[str, Any] | None


class FakeLlmRouter:
    """Deterministic scripted LLM router conforming to LlmRouterProtocol."""

    def __init__(self, responses: Sequence[ChatCompletionResult | Exception]) -> None:
        self._queue: list[ChatCompletionResult | Exception] = list(responses)
        self.calls: list[RecordedCall] = []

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
        del tools, temperature, max_tokens
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        self.calls.append(
            RecordedCall(
                role=role,
                messages=normalized,
                response_format=dict(response_format) if response_format is not None else None,
            )
        )
        if not self._queue:
            raise AssertionError(f"Unexpected LLM call for role={role.value}")
        next_item = self._queue.pop(0)
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


def _make_chat_result(
    role: ModelRole,
    content: str,
    *,
    prompt_tokens: int = 100,
    completion_tokens: int = 40,
) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=role,
        model=f"fake-{role.value}",
        content=content,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        latency_ms=12.5,
        finish_reason="stop",
    )


def _create_executor_and_dataset(
    tmp_path: Path,
) -> tuple[DataExecutor, DataObjectMeta, str]:
    store = ParquetStore(tmp_path / "parquet")
    executor = DataExecutor(store)
    rows = [
        {"channel": "organic", "revenue": 1200.0, "conversion_rate": 0.025},
        {"channel": "paid", "revenue": 800.0, "conversion_rate": 0.015},
    ]
    meta = store.write_rows(
        "obj_1",
        columns=("channel", "revenue", "conversion_rate"),
        rows=rows,
        source_kind="warehouse",
        column_additivity={
            "revenue": Additivity.ADDITIVE,
            "conversion_rate": Additivity.NON_ADDITIVE,
        },
    )
    preview = build_dual_output(meta, rows).rendered_text
    return executor, meta, preview


def _sample_rule(*, status: str = "active") -> BusinessRule:
    return BusinessRule(
        rule_key="maturity_window_caveat",
        name="归因成熟期提示",
        rule_type="caveat",
        rule_body="近端转化指标存在数据延迟，报告中必须披露尚未完全成熟的时间窗口。",
        applies_to_metrics=("conversion_rate",),
        severity="warning",
        status="active" if status == "active" else "inactive",
    )


def _sample_event(*, status: str = "active") -> BusinessEvent:
    return BusinessEvent(
        event_key="release_2026_05",
        title="客户端版本升级",
        description="全量渠道同步灰度上线新版结算页。",
        event_type="release",
        start_time=datetime(2026, 5, 1, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 5, 3, 23, 59, tzinfo=UTC),
        affected_metrics=("conversion_rate",),
        status="active" if status == "active" else "inactive",
    )


async def test_no_active_objects_passes_grounding_trivially(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "parquet")
    executor = DataExecutor(store)
    router = FakeLlmRouter([])
    pipeline = VerificationPipeline(router, executor)

    outcome = await pipeline.verify_and_refine(
        question="当前是否配置了活跃指标？",
        draft_answer="当前暂无可查询数据集。",
        policy=FAST_POLICY,
        working_memory=ProtectedWorkingMemory(),
    )

    assert outcome.final_text == "当前暂无可查询数据集。"
    assert outcome.grounding_passed is True
    assert outcome.grounding_rewrite_count == 0
    assert outcome.used_deterministic_fallback is False
    assert outcome.ungrounded_numbers == ()
    assert outcome.judge_status == "skipped"
    assert outcome.risk_banner is None
    assert router.calls == []


async def test_fast_mode_skips_self_judge_while_enforcing_grounding(tmp_path: Path) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter([])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), rules=(_sample_rule(),))

    draft = (
        "organic 渠道收入为 1200，paid 渠道收入为 800，合计收入 2000，转化率分别为 2.5% 与 1.5%。"
    )
    outcome = await pipeline.verify_and_refine(
        question="各渠道收入和转化率是多少？",
        draft_answer=draft,
        policy=FAST_POLICY,
        working_memory=wm,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.final_text == draft
    assert outcome.grounding_passed is True
    assert outcome.grounding_rewrite_count == 0
    assert outcome.used_deterministic_fallback is False
    assert outcome.judge_status == "skipped"
    assert outcome.risk_banner is None
    assert not any(call.role is ModelRole.JUDGE for call in router.calls)
    assert router.calls == []


async def test_grounding_catches_fabricated_number_and_single_rewrite_fixes_it(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter([])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,))
    captured_instructions: list[str] = []

    async def rewrite_fn(instruction: str) -> tuple[str, int, int]:
        captured_instructions.append(instruction)
        return (
            "organic 渠道转化率为 2.5%，paid 渠道转化率为 1.5%，总收入 2000。",
            150,
            60,
        )

    outcome = await pipeline.verify_and_refine(
        question="各渠道转化率表现如何？",
        draft_answer="organic 渠道转化率飙升至 3.45%，表现优异。",
        policy=FAST_POLICY,
        working_memory=wm,
        rewrite_fn=rewrite_fn,
        object_previews={meta.obj_id: preview},
    )

    assert len(captured_instructions) == 1
    assert "3.45" in captured_instructions[0]
    assert outcome.grounding_passed is True
    assert outcome.grounding_rewrite_count == 1
    assert outcome.used_deterministic_fallback is False
    assert outcome.ungrounded_numbers == ()
    assert "2.5%" in outcome.final_text
    assert outcome.judge_status == "skipped"
    assert outcome.prompt_tokens == 150
    assert outcome.completion_tokens == 60
    assert router.calls == []


async def test_grounding_rewrite_falls_back_to_reasoning_role_when_no_rewrite_fn(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter(
        [
            _make_chat_result(
                ModelRole.REASONING,
                "修正后结论：organic 渠道收入 1200，转化率 2.5%。",
                prompt_tokens=210,
                completion_tokens=55,
            )
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,))

    outcome = await pipeline.verify_and_refine(
        question="organic 渠道数据如何？",
        draft_answer="organic 渠道转化率为 7.89%。",
        policy=FAST_POLICY,
        working_memory=wm,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.grounding_rewrite_count == 1
    assert outcome.used_deterministic_fallback is False
    assert len(router.calls) == 1
    assert router.calls[0].role is ModelRole.REASONING
    assert outcome.prompt_tokens == 210
    assert outcome.completion_tokens == 55


async def test_repeated_hallucination_triggers_deterministic_parquet_fallback(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter([])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,))
    rewrite_calls = 0

    async def bad_rewrite_fn(instruction: str) -> tuple[str, int, int]:
        nonlocal rewrite_calls
        rewrite_calls += 1
        assert "3.45" in instruction
        return "重写后仍编造了 9.99% 的虚假转化率。", 90, 30

    outcome = await pipeline.verify_and_refine(
        question="各渠道转化率是多少？",
        draft_answer="转化率为 3.45%。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=bad_rewrite_fn,
        object_previews={meta.obj_id: preview},
    )

    assert rewrite_calls == 1
    assert outcome.grounding_passed is True
    assert outcome.grounding_rewrite_count == 1
    assert outcome.used_deterministic_fallback is True
    assert outcome.ungrounded_numbers == (9.99,)
    assert outcome.judge_status == "skipped"
    assert outcome.risk_banner is None
    assert "### 数据对象: obj_1" in outcome.final_text
    assert "9.99" not in outcome.final_text
    assert executor.verify_answer_numbers(outcome.final_text, (meta,)).passed is True
    assert not any(call.role is ModelRole.JUDGE for call in router.calls)


async def test_grounding_rewrite_error_or_blank_triggers_deterministic_fallback(
    tmp_path: Path,
) -> None:
    executor, meta, _ = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter(
        [
            RetryableTransientError("LLM_TRANSIENT_ERROR", "timeout"),
            _make_chat_result(ModelRole.REASONING, "   "),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,))

    outcome_err = await pipeline.verify_and_refine(
        question="收入汇总",
        draft_answer="总收入 99999。",
        policy=FAST_POLICY,
        working_memory=wm,
    )
    assert outcome_err.used_deterministic_fallback is True
    assert outcome_err.grounding_passed is True
    assert "### 数据对象: obj_1" in outcome_err.final_text

    outcome_blank = await pipeline.verify_and_refine(
        question="收入汇总",
        draft_answer="总收入 99999。",
        policy=FAST_POLICY,
        working_memory=wm,
    )
    assert outcome_blank.used_deterministic_fallback is True
    assert outcome_blank.grounding_passed is True
    assert "### 数据对象: obj_1" in outcome_blank.final_text


async def test_deep_self_judge_prompt_strictly_isolates_context(tmp_path: Path) -> None:
    executor, active_meta, active_preview = _create_executor_and_dataset(tmp_path)
    stale_meta = executor.store.write_rows(
        "obj_stale",
        columns=("channel", "revenue"),
        rows=[{"channel": "legacy", "revenue": 42.0}],
        source_kind="warehouse",
    )
    secret_cot_marker = "SECRET_MAIN_BRAIN_COT_DO_NOT_LEAK"
    secret_sql_err_marker = "SECRET_SQL_ERROR_LOG_999"

    wm = ProtectedWorkingMemory(
        rules=(_sample_rule(status="active"), _sample_rule(status="inactive")),
        events=(_sample_event(status="active"), _sample_event(status="inactive")),
        fewshots=(
            CertifiedFewShot(
                question="fewshot_should_not_leak",
                sql="SELECT 1",
                notes=secret_cot_marker,
            ),
        ),
        active_preferences=(
            ResolvedPreference(
                preference_key="display.unit",
                preference_value=secret_sql_err_marker,
                source_level=PreferenceSourceLevel.USER,
            ),
        ),
        data_objects=(active_meta, stale_meta),
        lineage_statuses={
            active_meta.obj_id: LineageStatus.ACTIVE,
            stale_meta.obj_id: LineageStatus.STALE,
        },
    )

    isolated = build_isolated_judge_messages(
        question="分析各渠道收入与转化率差异",
        draft_answer="organic 收入 1200（2.5%），paid 收入 800（1.5%）。",
        working_memory=wm,
        object_previews={
            active_meta.obj_id: active_preview,
            stale_meta.obj_id: "STALE_PREVIEW_SHOULD_NOT_APPEAR",
        },
    )
    assert len(isolated) == 2
    assert isolated[0]["role"] == "system"
    assert isolated[1]["role"] == "user"
    combined_prompt = isolated[0]["content"] + "\n" + isolated[1]["content"]

    assert "待核实线索" in isolated[0]["content"]
    assert "maturity_window_caveat" in combined_prompt
    assert "release_2026_05" in combined_prompt
    assert "obj_1" in combined_prompt
    assert "additivity=non_additive" in combined_prompt
    assert "organic | 1200.0 | 0.025" in combined_prompt

    # Strictly excluded: stale objects, fewshots, preferences, and main-brain CoT/error markers.
    assert "obj_stale" not in combined_prompt
    assert "STALE_PREVIEW_SHOULD_NOT_APPEAR" not in combined_prompt
    assert secret_cot_marker not in combined_prompt
    assert secret_sql_err_marker not in combined_prompt

    # Also verify runtime call passes json_object response_format and leaks nothing from rewrite_fn.
    router = FakeLlmRouter(
        [
            _make_chat_result(
                ModelRole.JUDGE,
                '```json\n{"passed": true, "summary": "统计与口径通过", "findings": []}\n```',
                prompt_tokens=180,
                completion_tokens=35,
            )
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    outcome = await pipeline.verify_and_refine(
        question="分析各渠道收入与转化率差异",
        draft_answer="organic 收入 1200（2.5%），paid 收入 800（1.5%）。",
        policy=DEEP_POLICY,
        working_memory=wm,
        object_previews={active_meta.obj_id: active_preview},
    )

    assert outcome.judge_status == "passed"
    assert outcome.judge_revision_count == 0
    assert outcome.risk_banner is None
    assert len(router.calls) == 1
    assert router.calls[0].role is ModelRole.JUDGE
    assert router.calls[0].response_format == {"type": "json_object"}
    sent_text = "\n".join(msg["content"] for msg in router.calls[0].messages)
    assert secret_cot_marker not in sent_text
    assert secret_sql_err_marker not in sent_text


async def test_deep_self_judge_catches_causal_overclaim_and_revises_once(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    judge_fail_json = json.dumps(
        {
            "passed": False,
            "summary": "存在未核实因果断定与归因窗口口径遗漏",
            "findings": [
                {
                    "category": "causal_overclaim",
                    "severity": "high",
                    "description": (
                        "在缺乏对照组证明的情况下，将客户端版本升级直接断定为转化率差异的唯一根因。"
                    ),
                    "suggestion": "请降级为“高嫌疑待核实线索”并补充对照组排查方向。",
                }
            ],
        },
        ensure_ascii=False,
    )
    judge_pass_json = json.dumps(
        {"passed": True, "summary": "修订后表述严谨且数值完整溯源", "findings": []},
        ensure_ascii=False,
    )
    router = FakeLlmRouter(
        [
            _make_chat_result(
                ModelRole.JUDGE, judge_fail_json, prompt_tokens=200, completion_tokens=80
            ),
            _make_chat_result(
                ModelRole.JUDGE, judge_pass_json, prompt_tokens=210, completion_tokens=40
            ),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(
        data_objects=(meta,),
        rules=(_sample_rule(),),
        events=(_sample_event(),),
    )
    revision_instructions: list[str] = []

    async def rewrite_fn(instruction: str) -> tuple[str, int, int]:
        revision_instructions.append(instruction)
        return (
            "organic 转化率为 2.5%，paid 为 1.5%。"
            "期间客户端版本升级与波动时间重合，列为高嫌疑待核实线索（尚缺对照组验证），"
            "同时需注意近端转化数据尚未完全成熟。",
            160,
            70,
        )

    outcome = await pipeline.verify_and_refine(
        question="为什么 organic 与 paid 转化率不同？",
        draft_answer="organic 转化率 2.5%，paid 转化率 1.5%，根本原因是客户端版本升级导致。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=rewrite_fn,
        object_previews={meta.obj_id: preview},
    )

    assert len(revision_instructions) == 1
    assert "归因外推" in revision_instructions[0]
    assert "高嫌疑待核实线索" in revision_instructions[0]
    assert outcome.grounding_passed is True
    assert outcome.used_deterministic_fallback is False
    assert outcome.judge_status == "revised_passed"
    assert outcome.judge_revision_count == 1
    assert outcome.risk_banner is None
    assert "高嫌疑待核实线索" in outcome.final_text
    assert len(router.calls) == 2
    assert all(call.role is ModelRole.JUDGE for call in router.calls)
    assert outcome.prompt_tokens == 200 + 160 + 210
    assert outcome.completion_tokens == 80 + 70 + 40


async def test_deep_self_judge_revision_hallucination_falls_back_cleanly(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    judge_fail_json = json.dumps(
        {
            "passed": False,
            "summary": "存在归因过度外推",
            "findings": [
                {
                    "category": "causal_overclaim",
                    "severity": "high",
                    "description": "缺乏对照组证明，不能直接断定为根因。",
                    "suggestion": "请降级为待核实线索。",
                }
            ],
        },
        ensure_ascii=False,
    )
    router = FakeLlmRouter([_make_chat_result(ModelRole.JUDGE, judge_fail_json)])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), events=(_sample_event(),))

    async def hallucinating_revision(_instruction: str) -> tuple[str, int, int]:
        return "修订稿（待核实线索）：转化率提升 88.88%。", 100, 30

    outcome = await pipeline.verify_and_refine(
        question="转化率波动原因",
        draft_answer="organic 转化率 2.5%，paid 1.5%，根因是版本升级。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=hallucinating_revision,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.used_deterministic_fallback is True
    assert outcome.ungrounded_numbers == (88.88,)
    assert outcome.judge_status == "residual_warning"
    assert outcome.judge_revision_count == 1
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert outcome.final_text.startswith(outcome.risk_banner)
    assert "### 数据对象: obj_1" in outcome.final_text
    assert "88.88" not in outcome.final_text
    assert len(router.calls) == 1


async def test_deep_self_judge_residual_warning_attaches_mandatory_risk_banner(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    finding_payload = {
        "category": "statistical_logic",
        "severity": "high",
        "description": "仍将不可加转化率直接做简单平均对比，可能扭曲总体结论。",
        "suggestion": "请改为加权口径或分渠道独立展示。",
    }
    judge_fail_json = json.dumps(
        {
            "passed": False,
            "summary": "统计逻辑仍有缺陷",
            "findings": [finding_payload],
        },
        ensure_ascii=False,
    )
    router = FakeLlmRouter(
        [
            _make_chat_result(ModelRole.JUDGE, judge_fail_json),
            _make_chat_result(ModelRole.JUDGE, judge_fail_json),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), rules=(_sample_rule(),))

    revised_body = "修订稿：organic 转化率 2.5%，paid 转化率 1.5%，整体平均转化率 2.0%。"

    async def stubborn_rewrite(_instruction: str) -> tuple[str, int, int]:
        return revised_body, 120, 45

    outcome = await pipeline.verify_and_refine(
        question="分析渠道转化率",
        draft_answer="初稿：organic 转化率 2.5%，paid 转化率 1.5%，简单均值 2.0%。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=stubborn_rewrite,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.used_deterministic_fallback is False
    assert outcome.judge_status == "residual_warning"
    assert outcome.judge_revision_count == 1
    assert len(outcome.judge_findings) == 1
    assert outcome.judge_findings[0].category == "statistical_logic"
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert finding_payload["description"] in outcome.risk_banner
    assert finding_payload["suggestion"] in outcome.risk_banner
    assert outcome.final_text == f"{outcome.risk_banner}\n\n{revised_body}"
    assert len(router.calls) == 2


@pytest.mark.parametrize(
    "judge_response",
    [
        TimeoutError("judge request timed out"),
        RetryableTransientError("LLM_TRANSIENT_ERROR", "upstream 504 gateway timeout"),
        FailClosedError("LLM_ROLE_NOT_CONFIGURED", "judge endpoint missing"),
        _make_chat_result(ModelRole.JUDGE, "not valid json at all"),
        _make_chat_result(ModelRole.JUDGE, '{"passed": "true", "findings": []}'),
        _make_chat_result(ModelRole.JUDGE, ""),
        _make_chat_result(ModelRole.JUDGE, "[1, 2, 3]"),
        _make_chat_result(ModelRole.JUDGE, '{"passed": false, "findings": "not_a_list"}'),
        _make_chat_result(ModelRole.JUDGE, '{"passed": false, "summary": 123, "findings": []}'),
        _make_chat_result(
            ModelRole.JUDGE,
            (
                '{"passed": false, "findings": '
                '[{"category": "invalid_cat", "severity": "high", "description": "bad"}]}'
            ),
        ),
    ],
)
async def test_deep_self_judge_outage_or_malformed_json_preserves_verified_report(
    tmp_path: Path,
    judge_response: ChatCompletionResult | Exception,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    router = FakeLlmRouter([judge_response])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), rules=(_sample_rule(),))
    verified_draft = "organic 收入 1200（转化率 2.5%），paid 收入 800（转化率 1.5%）。"

    outcome = await pipeline.verify_and_refine(
        question="各渠道收入和转化率分析",
        draft_answer=verified_draft,
        policy=DEEP_POLICY,
        working_memory=wm,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.used_deterministic_fallback is False
    assert outcome.judge_status == "unavailable"
    assert outcome.judge_revision_count == 0
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert "暂不可用" in outcome.risk_banner
    assert outcome.final_text == f"{outcome.risk_banner}\n\n{verified_draft}"


async def test_deep_self_judge_second_pass_outage_preserves_revised_verified_report(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    round1_fail = json.dumps(
        {
            "passed": False,
            "summary": "遗漏归因成熟期提示",
            "findings": [
                {
                    "category": "caveat_omission",
                    "severity": "medium",
                    "description": "未披露近端数据成熟期延迟提示。",
                    "suggestion": "补充口径提示。",
                }
            ],
        },
        ensure_ascii=False,
    )
    router = FakeLlmRouter(
        [
            _make_chat_result(ModelRole.JUDGE, round1_fail),
            TimeoutError("second judge timeout"),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), rules=(_sample_rule(),))
    revised_body = "organic 转化率 2.5%，paid 转化率 1.5%（注：近端数据存在延迟尚未完全成熟）。"

    async def rewrite_fn(_instruction: str) -> tuple[str, int, int]:
        return revised_body, 110, 40

    outcome = await pipeline.verify_and_refine(
        question="分析各渠道转化率",
        draft_answer="organic 转化率 2.5%，paid 转化率 1.5%。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=rewrite_fn,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.judge_status == "unavailable"
    assert outcome.judge_revision_count == 1
    assert len(outcome.judge_findings) == 1
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert "暂不可用" in outcome.risk_banner
    assert "未披露近端数据成熟期延迟提示" in outcome.risk_banner
    assert outcome.final_text == f"{outcome.risk_banner}\n\n{revised_body}"


def test_self_judge_finding_validation_and_banner_formatting() -> None:
    with pytest.raises(ValidationError):
        SelfJudgeFinding(category="other", severity="low", description="   ")

    finding = SelfJudgeFinding(
        category="caveat_omission",
        severity="medium",
        description="  缺少时区口径说明  ",
        suggestion="  补充数据统计时区  ",
    )
    assert finding.description == "缺少时区口径说明"
    assert finding.suggestion == "补充数据统计时区"

    banner_findings = format_audit_risk_banner([finding])
    assert AUDIT_RISK_BANNER_TITLE in banner_findings
    assert "[中｜口径与前提遗漏] 缺少时区口径说明（建议：补充数据统计时区）" in banner_findings

    banner_empty = format_audit_risk_banner(())
    assert AUDIT_RISK_BANNER_TITLE in banner_empty

    banner_unavailable = format_audit_risk_banner((), unavailable_reason="服务超时")
    assert AUDIT_RISK_BANNER_TITLE in banner_unavailable
    assert "服务超时" in banner_unavailable


async def test_deep_self_judge_revision_failure_preserves_verified_report_with_banner(
    tmp_path: Path,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    # Also cover passed=False with empty findings + non-empty summary synthesis.
    round1_fail = json.dumps(
        {"passed": False, "summary": "缺少归因延迟披露", "findings": []},
        ensure_ascii=False,
    )
    router = FakeLlmRouter(
        [
            _make_chat_result(ModelRole.JUDGE, round1_fail),
            RuntimeError("reasoning revision crashed"),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), rules=(_sample_rule(),))
    verified_draft = "organic 转化率 2.5%，paid 转化率 1.5%。"

    outcome = await pipeline.verify_and_refine(
        question="渠道转化率分析",
        draft_answer=verified_draft,
        policy=DEEP_POLICY,
        working_memory=wm,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.judge_status == "residual_warning"
    assert outcome.judge_revision_count == 1
    assert len(outcome.judge_findings) == 1
    assert outcome.judge_findings[0].description == "缺少归因延迟披露"
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert outcome.final_text == f"{outcome.risk_banner}\n\n{verified_draft}"


@pytest.mark.parametrize("severity", ["high", "medium"])
async def test_contradictory_passed_true_with_blocking_finding_forces_revision_or_banner(
    tmp_path: Path,
    severity: str,
) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    contradictory_json = json.dumps(
        {
            "passed": True,
            "summary": "看似通过但仍含中高风险项",
            "findings": [
                {
                    "category": "causal_overclaim",
                    "severity": severity,
                    "description": "缺少对照组证据却直接断定版本升级为唯一根因。",
                    "suggestion": "请降级为高嫌疑待核实线索。",
                }
            ],
        },
        ensure_ascii=False,
    )
    router = FakeLlmRouter(
        [
            _make_chat_result(ModelRole.JUDGE, contradictory_json),
            _make_chat_result(ModelRole.JUDGE, contradictory_json),
        ]
    )
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,), events=(_sample_event(),))
    revised_body = "organic 转化率 2.5%，paid 转化率 1.5%（高嫌疑待核实线索）。"

    async def rewrite_fn(_instruction: str) -> tuple[str, int, int]:
        return revised_body, 95, 35

    outcome = await pipeline.verify_and_refine(
        question="各渠道转化率波动原因？",
        draft_answer="organic 转化率 2.5%，paid 转化率 1.5%，根因是版本升级。",
        policy=DEEP_POLICY,
        working_memory=wm,
        rewrite_fn=rewrite_fn,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.grounding_passed is True
    assert outcome.judge_status == "residual_warning"
    assert outcome.judge_revision_count == 1
    assert len(outcome.judge_findings) == 1
    assert outcome.judge_findings[0].severity == severity
    assert outcome.risk_banner is not None
    assert AUDIT_RISK_BANNER_TITLE in outcome.risk_banner
    assert outcome.final_text == f"{outcome.risk_banner}\n\n{revised_body}"
    assert len(router.calls) == 2


async def test_passed_true_with_low_severity_note_only_passes(tmp_path: Path) -> None:
    executor, meta, preview = _create_executor_and_dataset(tmp_path)
    low_only_json = json.dumps(
        {
            "passed": True,
            "summary": "总体通过，仅有轻微表达建议",
            "findings": [
                {
                    "category": "other",
                    "severity": "low",
                    "description": "可考虑补充图例说明以增强可读性。",
                }
            ],
        },
        ensure_ascii=False,
    )
    router = FakeLlmRouter([_make_chat_result(ModelRole.JUDGE, low_only_json)])
    pipeline = VerificationPipeline(router, executor)
    wm = ProtectedWorkingMemory(data_objects=(meta,))
    draft = "organic 收入 1200（转化率 2.5%），paid 收入 800（转化率 1.5%）。"

    outcome = await pipeline.verify_and_refine(
        question="各渠道收入和转化率",
        draft_answer=draft,
        policy=DEEP_POLICY,
        working_memory=wm,
        object_previews={meta.obj_id: preview},
    )

    assert outcome.judge_status == "passed"
    assert outcome.judge_revision_count == 0
    assert outcome.risk_banner is None
    assert len(outcome.judge_findings) == 1
    assert outcome.judge_findings[0].severity == "low"
    assert outcome.final_text == draft
    assert len(router.calls) == 1
