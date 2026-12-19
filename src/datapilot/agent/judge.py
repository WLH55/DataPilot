"""Dual post-execution quality gates: 0-Token number grounding and Deep Self-Judge.

Layer 3 quality verification pipeline enforcing:
1. Mandatory 0-Token number provenance verification across both Fast and Deep modes
   (at most one rewrite on mismatch, then deterministic Parquet summary fallback).
2. Deep-mode independent-context Self-Judge (ModelRole.JUDGE) auditing statistical logic,
   omitted business rule caveats, and unverified causal overclaims in a fresh context that
   strictly excludes main-brain chain-of-thought and tool trial-and-error logs.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from datapilot.agent.state import (
    DataExecutorProtocol,
    JudgeStatus,
    LlmRouterProtocol,
    ProtectedWorkingMemory,
)
from datapilot.core.contracts import Additivity, DataObjectMeta
from datapilot.core.errors import DataPilotError
from datapilot.core.policy import HarnessPolicy
from datapilot.llm.config import ModelRole
from datapilot.semantic.models import BusinessEvent, BusinessRule

type FindingCategory = Literal[
    "statistical_logic",
    "causal_overclaim",
    "caveat_omission",
    "other",
]
type FindingSeverity = Literal["high", "medium", "low"]
type RewriteCallable = Callable[[str], Awaitable[tuple[str, int, int]]]

AUDIT_RISK_BANNER_TITLE = "独立审计风险提示"

_CATEGORY_LABELS: Mapping[FindingCategory, str] = {
    "statistical_logic": "统计逻辑",
    "causal_overclaim": "归因外推",
    "caveat_omission": "口径与前提遗漏",
    "other": "其他审计风险",
}
_SEVERITY_LABELS: Mapping[FindingSeverity, str] = {
    "high": "高",
    "medium": "中",
    "low": "低",
}
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)

_JUDGE_SYSTEM_PROMPT = (
    "你是一名独立、审慎的数据分析质量审计专家（Self-Judge）。\n"
    "你只依据本次提供的用户问题、已检索的业务规则与业务事件、有效数据对象摘要以及待审计报告草稿进行客观审查，"
    "严禁脑补未提供的数据或背景。\n\n"
    "请严格审查以下三类核心风险：\n"
    "1. statistical_logic（统计逻辑错误）：例如将重叠人群的均值或不可加比率直接相加或简单算术平均、"
    "混淆统计口径与分母粒度，或结论与已提供的数据对象结构/样例明显矛盾。\n"
    "2. caveat_omission（口径与前提遗漏）：遗漏已检索业务规则（Rules）中声明的关键前提、"
    "归因/成熟度延迟提示、口径限制或数据范围约束。\n"
    "3. causal_overclaim（过度因果断定）：在缺乏对照组或因果实验证据的情况下，"
    "将时间巧合或未证实的业务事件直接断定为确定根因；此类表述必须要求降级为“待核实线索”或“高嫌疑待核实线索”。\n\n"
    "输出要求（必须且只能输出严格 JSON 对象，不要输出额外解释）：\n"
    "{\n"
    '  "passed": true 或 false,\n'
    '  "summary": "一句话审计总结",\n'
    '  "findings": [\n'
    "    {\n"
    '      "category": "statistical_logic" | "causal_overclaim" | "caveat_omission" | "other",\n'
    '      "severity": "high" | "medium" | "low",\n'
    '      "description": "具体风险描述",\n'
    '      "suggestion": "明确修改建议（例如降级为待核实线索或补充对应规则口径提示）"\n'
    "    }\n"
    "  ]\n"
    "}\n"
    '若不存在实质性统计、口径或因果风险，返回 "passed": true 且 "findings": []；\n'
    '若存在任意中高风险问题，必须返回 "passed": false 并逐条列出 findings。'
)

_DEFAULT_REWRITE_SYSTEM_PROMPT = (
    "你是严谨的数据分析助手。请严格按照修正指令修订分析报告草稿：\n"
    "1. 所有数字、百分比与变化幅度的引用必须严格来自已查询的有效数据对象，"
    "严禁编造或推测任何未出现的数据。\n"
    "2. 保留已有真实数据结论，修复审计指出的统计逻辑、口径提示遗漏或过度因果断定"
    "（缺乏对照组证据时降级为“待核实线索”或“高嫌疑待核实线索”）。\n"
    "3. 直接输出修订后的完整报告正文，不要输出思维过程或多余前缀。"
)


class SelfJudgeFinding(BaseModel):
    """Single structured audit finding emitted by the isolated Self-Judge."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: FindingCategory
    severity: FindingSeverity
    description: str = Field(min_length=1)
    suggestion: str = ""

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Finding description must be non-empty.")
        return cleaned

    @field_validator("suggestion")
    @classmethod
    def _clean_suggestion(cls, value: str) -> str:
        return value.strip()


class SelfJudgeVerdict(BaseModel):
    """Structured verdict parsed from the independent Self-Judge JSON output."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    findings: tuple[SelfJudgeFinding, ...] = ()
    summary: str = ""

    @field_validator("summary")
    @classmethod
    def _clean_summary(cls, value: str) -> str:
        return value.strip()


class VerificationOutcome(BaseModel):
    """Final outcome of dual post-execution verification (0-Token grounding + Deep Self-Judge).

    Notes on banner placement:
        Whenever ``judge_status`` is ``"residual_warning"`` or ``"unavailable"``,
        ``risk_banner`` contains the standalone disclaimer banner and ``final_text``
        already has ``risk_banner`` prepended at the top (separated by a blank line) so
        callers rendering ``final_text`` directly always display the mandatory warning.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    final_text: str
    grounding_passed: bool
    grounding_rewrite_count: int = Field(ge=0)
    used_deterministic_fallback: bool
    ungrounded_numbers: tuple[float, ...] = ()
    judge_status: JudgeStatus
    judge_findings: tuple[SelfJudgeFinding, ...] = ()
    judge_revision_count: int = Field(ge=0)
    risk_banner: str | None = None
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)


def _format_rules_section(rules: Sequence[BusinessRule]) -> str:
    active = [rule for rule in rules if rule.status == "active"]
    if not active:
        return "（无）"
    lines: list[str] = []
    for rule in active:
        scope_parts: list[str] = []
        if rule.applies_to_tables:
            scope_parts.append(f"tables={','.join(rule.applies_to_tables)}")
        if rule.applies_to_metrics:
            scope_parts.append(f"metrics={','.join(rule.applies_to_metrics)}")
        scope_suffix = f" [{'; '.join(scope_parts)}]" if scope_parts else ""
        lines.append(
            f"- [{rule.severity}] {rule.name} ({rule.rule_key}, type={rule.rule_type}): "
            f"{rule.rule_body}{scope_suffix}"
        )
    return "\n".join(lines)


def _format_events_section(events: Sequence[BusinessEvent]) -> str:
    active = [event for event in events if event.status == "active"]
    if not active:
        return "（无）"
    lines: list[str] = []
    for event in active:
        end_label = event.end_time.isoformat() if event.end_time is not None else "ongoing"
        window = f"{event.start_time.isoformat()} ~ {end_label}"
        scope_parts: list[str] = []
        if event.affected_tables:
            scope_parts.append(f"tables={','.join(event.affected_tables)}")
        if event.affected_metrics:
            scope_parts.append(f"metrics={','.join(event.affected_metrics)}")
        scope_suffix = f" [{'; '.join(scope_parts)}]" if scope_parts else ""
        desc = f" | {event.description}" if event.description.strip() else ""
        lines.append(
            f"- {event.title} ({event.event_key}, type={event.event_type}, window={window})"
            f"{desc}{scope_suffix}"
        )
    return "\n".join(lines)


def _format_objects_section(
    active_objects: Sequence[DataObjectMeta],
    object_previews: Mapping[str, str] | None,
) -> str:
    if not active_objects:
        return "（无）"
    blocks: list[str] = []
    for obj in active_objects:
        col_specs = [
            f"{col.name}({col.data_type.value}, additivity={col.additivity.value})"
            if col.additivity is not Additivity.NONE
            else f"{col.name}({col.data_type.value})"
            for col in obj.columns
        ]
        upstream = f" | upstream={','.join(obj.upstream_ids)}" if obj.upstream_ids else ""
        header = (
            f"- obj_id={obj.obj_id} | source={obj.source_kind} | rows={obj.row_count}{upstream}\n"
            f"  columns: {', '.join(col_specs)}"
        )
        preview = object_previews.get(obj.obj_id, "").strip() if object_previews else ""
        if preview:
            blocks.append(f"{header}\n  preview:\n{preview}")
        else:
            blocks.append(header)
    return "\n".join(blocks)


def build_isolated_judge_messages(
    *,
    question: str,
    draft_answer: str,
    working_memory: ProtectedWorkingMemory,
    object_previews: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Build a brand-new isolated message list for Deep Self-Judge.

    Includes ONLY the static judge rubric, user question, retrieved active business rules
    and events, active DataObjectMeta schema/preview summaries, and the draft answer.
    Strictly excludes main-brain chain-of-thought, prior assistant turns, and tool logs.
    """
    active_objects = working_memory.active_data_objects()
    user_sections = [
        f"## 用户问题\n{question.strip()}",
        f"## 已检索业务规则与口径约束\n{_format_rules_section(working_memory.rules)}",
        f"## 已检索业务事件\n{_format_events_section(working_memory.events)}",
        f"## 有效数据对象摘要\n{_format_objects_section(active_objects, object_previews)}",
        f"## 待审计报告草稿\n{draft_answer}",
    ]
    return [
        {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(user_sections)},
    ]


def format_audit_risk_banner(
    findings: Sequence[SelfJudgeFinding],
    *,
    unavailable_reason: str | None = None,
) -> str:
    """Render a visible top-level Chinese risk banner for residual findings or outages."""
    lines: list[str] = [f"> **【{AUDIT_RISK_BANNER_TITLE}】**"]
    clean_reason = unavailable_reason.strip() if unavailable_reason else ""
    if clean_reason:
        lines.append(
            f"> 独立逻辑与归因审计当前暂不可用（原因：{clean_reason}）。"
            "本报告已保留经数据溯源校验的正文与图表，但统计口径与因果归因结论请结合原始数据人工复核。"
        )
    elif findings:
        lines.append("> 报告数值已通过数据溯源校验，但独立审计在修订后仍检出以下待人工复核风险：")
    else:
        lines.append(
            "> 独立审计未完全通过，已保留经数据溯源校验的正文与图表，请人工复核统计口径与因果结论。"
        )
    for finding in findings:
        cat_label = _CATEGORY_LABELS[finding.category]
        sev_label = _SEVERITY_LABELS[finding.severity]
        item = f"> - [{sev_label}｜{cat_label}] {finding.description}"
        if finding.suggestion:
            item += f"（建议：{finding.suggestion}）"
        lines.append(item)
    return "\n".join(lines)


def _prepend_risk_banner(banner: str, body: str) -> str:
    clean_body = body.strip()
    if not clean_body:
        return banner
    return f"{banner}\n\n{clean_body}"


def _parse_judge_verdict(raw_content: str) -> SelfJudgeVerdict:
    """Strictly parse and validate Self-Judge JSON output at the LLM boundary."""
    stripped = raw_content.strip()
    if not stripped:
        raise ValueError("Self-Judge returned an empty response.")
    fenced = _CODE_FENCE_RE.match(stripped)
    candidate_json = fenced.group(1) if fenced else stripped
    payload: Any = json.loads(candidate_json)
    if not isinstance(payload, dict):
        raise ValueError("Self-Judge JSON payload must be an object.")
    raw_passed = payload.get("passed")
    if not isinstance(raw_passed, bool):
        raise ValueError("Self-Judge JSON must include a boolean 'passed' field.")
    raw_summary = payload.get("summary", "")
    if raw_summary is None:
        raw_summary = ""
    if not isinstance(raw_summary, str):
        raise ValueError("Self-Judge JSON 'summary' field must be a string.")
    raw_findings = payload.get("findings", [])
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise ValueError("Self-Judge JSON 'findings' field must be a list.")
    parsed_findings: list[SelfJudgeFinding] = []
    for item in raw_findings:
        if not isinstance(item, dict):
            raise ValueError("Each Self-Judge finding entry must be an object.")
        parsed_findings.append(SelfJudgeFinding.model_validate(item))
    has_blocking_finding = any(
        finding.severity in ("high", "medium") for finding in parsed_findings
    )
    effective_passed = False if has_blocking_finding else raw_passed
    if not effective_passed and not parsed_findings and raw_summary.strip():
        parsed_findings.append(
            SelfJudgeFinding(
                category="other",
                severity="medium",
                description=raw_summary.strip(),
            )
        )
    return SelfJudgeVerdict(
        passed=effective_passed,
        findings=tuple(parsed_findings),
        summary=raw_summary,
    )


def _build_grounding_rewrite_instruction(
    ungrounded_numbers: Sequence[float],
    ungrounded_tokens: Sequence[str],
) -> str:
    tokens_display = ", ".join(ungrounded_tokens) if ungrounded_tokens else "无"
    nums_display = ", ".join(str(num) for num in ungrounded_numbers)
    return (
        "0-Token 数值溯源校验未通过。"
        "以下数字在当前有效查询结果（Parquet 数据对象）中不存在或无法推导：\n"
        f"- 未溯源原始写法：{tokens_display}\n"
        f"- 未溯源数值列表：[{nums_display}]\n"
        "请严格基于当前有效查询结果重写报告正文：删除或修正上述未溯源数字，"
        "严禁编造、估算或臆造任何未在查询结果中出现的数值与百分比。"
    )


def _build_judge_revision_instruction(verdict: SelfJudgeVerdict) -> str:
    lines: list[str] = ["独立逻辑与归因审计（Self-Judge）发现以下问题，请对分析报告进行一次修订："]
    if verdict.summary:
        lines.append(f"审计总结：{verdict.summary}")
    for idx, finding in enumerate(verdict.findings, start=1):
        cat_label = _CATEGORY_LABELS[finding.category]
        sev_label = _SEVERITY_LABELS[finding.severity]
        entry = f"{idx}. [{sev_label}｜{cat_label}] {finding.description}"
        if finding.suggestion:
            entry += f"；建议：{finding.suggestion}"
        lines.append(entry)
    lines.append(
        "修订硬约束：修复上述统计逻辑、口径提示遗漏或过度因果断定"
        "（缺乏对照组证据时降级为“待核实线索”或“高嫌疑待核实线索”），"
        "同时确保修订后的所有数字仍严格来源于已查询的有效数据对象，不得引入任何未溯源数值。"
    )
    return "\n".join(lines)


def _build_default_rewrite_messages(
    *,
    question: str,
    current_text: str,
    instruction: str,
    working_memory: ProtectedWorkingMemory,
    object_previews: Mapping[str, str] | None,
) -> list[dict[str, str]]:
    active_objects = working_memory.active_data_objects()
    sections = [
        f"## 用户问题\n{question.strip()}",
        f"## 已检索业务规则\n{_format_rules_section(working_memory.rules)}",
        f"## 已检索业务事件\n{_format_events_section(working_memory.events)}",
        f"## 有效数据对象摘要\n{_format_objects_section(active_objects, object_previews)}",
        f"## 当前草稿\n{current_text}",
        f"## 修正指令\n{instruction}",
    ]
    return [
        {"role": "system", "content": _DEFAULT_REWRITE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def _format_judge_error_reason(exc: BaseException) -> str:
    if isinstance(exc, DataPilotError):
        return f"{exc.code}: {exc.message}"
    if isinstance(exc, (json.JSONDecodeError, ValidationError, ValueError)):
        return f"审计模型返回格式异常（{exc.__class__.__name__}）"
    if isinstance(exc, TimeoutError):
        return "审计模型请求超时"
    return f"审计服务调用失败（{exc.__class__.__name__}）"


class VerificationPipeline:
    """Dual quality-gate controller: 0-Token grounding (Fast & Deep) + Deep Self-Judge."""

    def __init__(
        self,
        llm_router: LlmRouterProtocol,
        data_executor: DataExecutorProtocol,
    ) -> None:
        self._llm_router = llm_router
        self._data_executor = data_executor

    async def _invoke_rewrite(
        self,
        *,
        question: str,
        current_text: str,
        instruction: str,
        working_memory: ProtectedWorkingMemory,
        rewrite_fn: RewriteCallable | None,
        object_previews: Mapping[str, str] | None,
    ) -> tuple[str, int, int]:
        if rewrite_fn is not None:
            return await rewrite_fn(instruction)
        messages = _build_default_rewrite_messages(
            question=question,
            current_text=current_text,
            instruction=instruction,
            working_memory=working_memory,
            object_previews=object_previews,
        )
        response = await self._llm_router.chat(ModelRole.REASONING, messages)
        return response.content, response.prompt_tokens, response.completion_tokens

    async def _run_isolated_judge(
        self,
        *,
        question: str,
        draft_answer: str,
        working_memory: ProtectedWorkingMemory,
        object_previews: Mapping[str, str] | None,
    ) -> tuple[SelfJudgeVerdict | None, str | None, int, int]:
        isolated_messages = build_isolated_judge_messages(
            question=question,
            draft_answer=draft_answer,
            working_memory=working_memory,
            object_previews=object_previews,
        )
        prompt_tokens = 0
        completion_tokens = 0
        try:
            response = await self._llm_router.chat(
                ModelRole.JUDGE,
                isolated_messages,
                response_format={"type": "json_object"},
            )
            prompt_tokens = response.prompt_tokens
            completion_tokens = response.completion_tokens
            verdict = _parse_judge_verdict(response.content)
        except (
            DataPilotError,
            TimeoutError,
            ConnectionError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            return None, _format_judge_error_reason(exc), prompt_tokens, completion_tokens
        return verdict, None, prompt_tokens, completion_tokens

    async def verify_and_refine(
        self,
        *,
        question: str,
        draft_answer: str,
        policy: HarnessPolicy,
        working_memory: ProtectedWorkingMemory,
        rewrite_fn: RewriteCallable | None = None,
        object_previews: Mapping[str, str] | None = None,
    ) -> VerificationOutcome:
        """Run mandatory 0-Token grounding and (when enabled) Deep isolated Self-Judge."""
        active_objects = working_memory.active_data_objects()
        prompt_tokens = 0
        completion_tokens = 0
        grounding_rewrite_count = 0
        current_text = draft_answer

        def _outcome(
            final_text: str,
            *,
            judge_status: JudgeStatus,
            used_deterministic_fallback: bool = False,
            ungrounded_numbers: tuple[float, ...] = (),
            judge_findings: tuple[SelfJudgeFinding, ...] = (),
            judge_revision_count: int = 0,
            risk_banner: str | None = None,
        ) -> VerificationOutcome:
            return VerificationOutcome(
                final_text=final_text,
                grounding_passed=True,
                grounding_rewrite_count=grounding_rewrite_count,
                used_deterministic_fallback=used_deterministic_fallback,
                ungrounded_numbers=ungrounded_numbers,
                judge_status=judge_status,
                judge_findings=judge_findings,
                judge_revision_count=judge_revision_count,
                risk_banner=risk_banner,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )

        # Stage 1: Mandatory 0-Token answer_numbers grounding gate (Fast & Deep).
        if active_objects:
            initial_report = self._data_executor.verify_answer_numbers(current_text, active_objects)
            if not initial_report.passed:
                grounding_rewrite_count = 1
                instruction = _build_grounding_rewrite_instruction(
                    initial_report.ungrounded_numbers,
                    initial_report.ungrounded_tokens,
                )
                rewritten = ""
                try:
                    rewritten, p_tok, c_tok = await self._invoke_rewrite(
                        question=question,
                        current_text=current_text,
                        instruction=instruction,
                        working_memory=working_memory,
                        rewrite_fn=rewrite_fn,
                        object_previews=object_previews,
                    )
                    prompt_tokens += p_tok
                    completion_tokens += c_tok
                except (DataPilotError, TimeoutError, ConnectionError, OSError, RuntimeError):
                    rewritten = ""
                recheck_report = (
                    self._data_executor.verify_answer_numbers(rewritten, active_objects)
                    if rewritten.strip()
                    else initial_report
                )
                if rewritten.strip() and recheck_report.passed:
                    current_text = rewritten
                else:
                    fallback_text = self._data_executor.format_grounded_fallback_summary(
                        active_objects
                    )
                    return _outcome(
                        fallback_text,
                        judge_status="skipped",
                        used_deterministic_fallback=True,
                        ungrounded_numbers=recheck_report.ungrounded_numbers,
                    )

        # Stage 2: Deep-only independent-context Self-Judge post-hook.
        if not policy.enable_self_judge:
            return _outcome(current_text, judge_status="skipped")

        verdict1, err1, j1_p, j1_c = await self._run_isolated_judge(
            question=question,
            draft_answer=current_text,
            working_memory=working_memory,
            object_previews=object_previews,
        )
        prompt_tokens += j1_p
        completion_tokens += j1_c

        if verdict1 is None:
            banner = format_audit_risk_banner((), unavailable_reason=err1)
            return _outcome(
                _prepend_risk_banner(banner, current_text),
                judge_status="unavailable",
                risk_banner=banner,
            )

        if verdict1.passed:
            return _outcome(
                current_text,
                judge_status="passed",
                judge_findings=verdict1.findings,
            )

        # At most one revision cycle guided by structured Self-Judge findings.
        revised_text = ""
        try:
            revised_text, r_p, r_c = await self._invoke_rewrite(
                question=question,
                current_text=current_text,
                instruction=_build_judge_revision_instruction(verdict1),
                working_memory=working_memory,
                rewrite_fn=rewrite_fn,
                object_previews=object_previews,
            )
            prompt_tokens += r_p
            completion_tokens += r_c
        except (DataPilotError, TimeoutError, ConnectionError, OSError, RuntimeError):
            revised_text = ""

        if not revised_text.strip():
            banner = format_audit_risk_banner(verdict1.findings)
            return _outcome(
                _prepend_risk_banner(banner, current_text),
                judge_status="residual_warning",
                judge_findings=verdict1.findings,
                judge_revision_count=1,
                risk_banner=banner,
            )

        # Re-run 0-Token grounding on revised text; fall back deterministically on hallucination.
        if active_objects:
            revised_grounding = self._data_executor.verify_answer_numbers(
                revised_text, active_objects
            )
            if not revised_grounding.passed:
                fallback_text = self._data_executor.format_grounded_fallback_summary(active_objects)
                banner = format_audit_risk_banner(verdict1.findings)
                return _outcome(
                    _prepend_risk_banner(banner, fallback_text),
                    judge_status="residual_warning",
                    used_deterministic_fallback=True,
                    ungrounded_numbers=revised_grounding.ungrounded_numbers,
                    judge_findings=verdict1.findings,
                    judge_revision_count=1,
                    risk_banner=banner,
                )

        current_text = revised_text
        verdict2, err2, j2_p, j2_c = await self._run_isolated_judge(
            question=question,
            draft_answer=current_text,
            working_memory=working_memory,
            object_previews=object_previews,
        )
        prompt_tokens += j2_p
        completion_tokens += j2_c

        if verdict2 is None:
            banner = format_audit_risk_banner(verdict1.findings, unavailable_reason=err2)
            return _outcome(
                _prepend_risk_banner(banner, current_text),
                judge_status="unavailable",
                judge_findings=verdict1.findings,
                judge_revision_count=1,
                risk_banner=banner,
            )

        if verdict2.passed:
            return _outcome(
                current_text,
                judge_status="revised_passed",
                judge_findings=verdict2.findings,
                judge_revision_count=1,
            )

        banner = format_audit_risk_banner(verdict2.findings)
        return _outcome(
            _prepend_risk_banner(banner, current_text),
            judge_status="residual_warning",
            judge_findings=verdict2.findings,
            judge_revision_count=1,
            risk_banner=banner,
        )


__all__ = [
    "AUDIT_RISK_BANNER_TITLE",
    "FindingCategory",
    "FindingSeverity",
    "RewriteCallable",
    "SelfJudgeFinding",
    "SelfJudgeVerdict",
    "VerificationOutcome",
    "VerificationPipeline",
    "build_isolated_judge_messages",
    "format_audit_risk_banner",
]
