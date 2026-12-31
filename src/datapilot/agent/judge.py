"""Fresh-context Function Calling Self-Judge for deep analysis reports (Spec D)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from datapilot.agent.budget import (
    JUDGE_REVISION_PREFIX,
    MAX_TOOL_CELL_CHARS,
    MAX_TOOL_PREVIEW_ROWS,
    truncate_rows_preview,
)
from datapilot.agent.grounding import MaterializedDataObject
from datapilot.core.contracts import (
    ChatMessage,
    JudgeIssue,
    JudgeIssueSeverity,
    JudgeReview,
    JudgeVerdictStatus,
    serialize_judge_review,
)
from datapilot.llm.chat import LlmError, ModelRouter, TokenUsage, ToolChoice, ToolDefinition
from datapilot.observability import get_logger

logger = get_logger(__name__)

MAX_DOSSIER_RULES_CHARS = 4_000
MAX_DOSSIER_TABLES_CHARS = 3_000
MAX_DOSSIER_ANCHORS_CHARS = 1_500
MAX_DOSSIER_METRICS_CHARS = 5_500
MAX_DOSSIER_OBJECTS_CHARS = 18_000
MAX_DOSSIER_DRAFT_CHARS = 12_000

__all__ = [
    "SUBMIT_JUDGE_VERDICT_TOOL_DEFINITION",
    "build_judge_dossier",
    "build_judge_revision_prompt",
    "extract_semantic_evidence_from_messages",
    "run_self_judge",
    "serialize_judge_review",
]


class _StrictJudgeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _JudgeIssueInput(_StrictJudgeModel):
    category: str = Field(min_length=1, max_length=64)
    severity: JudgeIssueSeverity
    finding: str = Field(min_length=1, max_length=1000)
    suggestion: str = Field(default="", max_length=1000)


class _JudgeVerdictInput(_StrictJudgeModel):
    verdict: Literal["pass", "revise"]
    summary: str = Field(default="", max_length=1000)
    issues: list[_JudgeIssueInput] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def _validate_revise_requires_issues(self) -> Self:
        if self.verdict == "revise" and not self.issues:
            raise ValueError("verdict='revise' 时 issues 不能为空，请列出具体问题或改为 pass")
        return self


SUBMIT_JUDGE_VERDICT_TOOL_DEFINITION = ToolDefinition(
    name="submit_judge_verdict",
    description=(
        "提交独立审稿结论：核查报告是否严格遵循语义层规则/公式、SQL 过滤条件、数据实体对应关系、"
        "成熟期/水位线提醒与因果严谨度，输出结构化分级问题清单。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "verdict": {
                "type": "string",
                "enum": ["pass", "revise"],
                "description": "存在任一 high 级硬错时必须选 revise；无硬错时选 pass",
            },
            "summary": {
                "type": "string",
                "description": "1~2 句精炼中文审稿总评",
            },
            "issues": {
                "type": "array",
                "description": "发现的问题或补充核查建议列表；无问题时为空数组",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "description": (
                                "问题分类：formula_mismatch / entity_swap / missing_rule_caveat / "
                                "unsupported_causality / incomplete_scope / chart_mismatch / other"
                            ),
                        },
                        "severity": {
                            "type": "string",
                            "enum": ["high", "medium"],
                            "description": (
                                "high=硬错需返工(SQL漏条件/公式写偏/实体张冠李戴/把未成熟期当崩盘)；"
                                "medium=轻微提醒或延伸建议(不返工，直接附于报告)"
                            ),
                        },
                        "finding": {
                            "type": "string",
                            "description": "指明具体哪张表/哪条 SQL/哪句正文与证据矛盾",
                        },
                        "suggestion": {
                            "type": "string",
                            "description": "具体可执行的修正建议或核实方向",
                        },
                    },
                    "required": ["category", "severity", "finding"],
                },
            },
        },
        "required": ["verdict", "summary", "issues"],
    },
)

_JUDGE_SYSTEM_PROMPT = (
    "你是 DataPilot 独立数据分析审稿裁判（Fresh-Context Critic）。\n"
    "你没有看过主大脑的中间推理过程，也不能查询数据库；"
    "请严格对照下方 4 份结构化证据卷宗审查报告：\n"
    "1. **口径与 SQL 忠实度**：检查实际 SQL 是否遵循召回的官方指标公式、过滤条件、"
    "停用/脏行排除、半可加/不可加约束，以及时间区间是否与提问对齐。\n"
    "2. **实体与数字对应**：检查正文对国家/渠道/项目/日期等实体的排名与数值引用"
    "是否与数据表预览逐行一致，严抓张冠李戴或单位写错。\n"
    "3. **时效与成熟期提醒**：结合基准日期、表水位线与业务规则（如归因成熟期），"
    "检查是否把未成熟数据直接定性为真实下滑或崩盘。\n"
    "4. **因果与证据严谨度**：严禁在缺乏对照数据时把猜测说成确凿因果；"
    "无直接证据支撑的猜想必须降级标注为「待核实线索」。\n\n"
    "分级铁律：\n"
    "- `high`（必须返工）：SQL 漏关键过滤/口径错误、实体数值张冠李戴、"
    "严重漏掉成熟期提醒导致误导结论、或大段无依据硬下因果结论。\n"
    "- `medium`（不返工，仅作报告附注提示）：措辞可更严谨、或建议用户下一步补充核查的方向。\n"
    "- 不要吹毛求疵：若 SQL、数字、口径提醒与证据链均扎实，直接判 `pass` 且 `issues=[]`。\n"
    "请务必通过调用 `submit_judge_verdict` 工具提交最终结构化审稿结果。"
)


def extract_semantic_evidence_from_messages(
    messages: Sequence[ChatMessage],
) -> dict[str, Any]:
    """Extract deduplicated semantic metrics, rules, watermarks, and anchors from tool receipts.

    Reading directly from working_messages ensures evidence survives waiting_user restarts.
    Keys are ordered newest-first so current-turn definitions win if section budgets trim tails.
    """
    metrics_by_key: dict[str, dict[str, Any]] = {}
    rules_by_key: dict[str, dict[str, Any]] = {}
    tables_by_ref: dict[str, dict[str, Any]] = {}
    anchors_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}

    metric_fields = (
        "code",
        "name",
        "kind",
        "desc",
        "additivity",
        "unit",
        "routes",
        "algorithm",
        "tables",
        "deps",
        "reference_sql",
    )
    rule_fields = ("code", "name", "desc", "sql")
    table_fields = (
        "name",
        "grain",
        "partition_column",
        "watermark_date",
        "lookback_days",
        "default_filter",
    )

    for msg in messages:
        if msg.role != "tool" or msg.name not in ("retrieve_context", "expand_table"):
            continue
        raw_content = (msg.content or "").strip()
        if not raw_content or raw_content.startswith("[已折叠:"):
            continue
        try:
            payload = json.loads(raw_content)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, Mapping):
            continue

        raw_metrics = payload.get("metrics")
        if isinstance(raw_metrics, list):
            for m in raw_metrics:
                if not isinstance(m, Mapping):
                    continue
                code = str(m.get("code") or m.get("name") or "").strip()
                if not code:
                    continue
                metrics_by_key.pop(code, None)
                metrics_by_key[code] = {
                    k: m[k] for k in metric_fields if k in m and m[k] not in (None, "", [], {})
                }

        raw_rules = payload.get("rules")
        if isinstance(raw_rules, list):
            for r in raw_rules:
                if not isinstance(r, Mapping):
                    continue
                key = str(r.get("code") or r.get("name") or r.get("desc") or "").strip()
                if not key:
                    continue
                rules_by_key.pop(key, None)
                rules_by_key[key] = {
                    k: r[k] for k in rule_fields if k in r and r[k] not in (None, "")
                }

        raw_tables = payload.get("tables")
        candidates: list[Mapping[str, Any]] = []
        if isinstance(raw_tables, list):
            candidates.extend(t for t in raw_tables if isinstance(t, Mapping))
        single_table = payload.get("table")
        if isinstance(single_table, Mapping):
            candidates.append(single_table)
        for t in candidates:
            ref = str(t.get("table_ref") or "").strip()
            if not ref:
                continue
            existing = tables_by_ref.pop(ref, {})
            merged: dict[str, Any] = {"table_ref": ref}
            for f in table_fields:
                val = t.get(f)
                if val in (None, ""):
                    val = existing.get(f)
                if val not in (None, ""):
                    merged[f] = val
            tables_by_ref[ref] = merged

        raw_anchors = payload.get("value_anchors")
        if isinstance(raw_anchors, list):
            for a in raw_anchors:
                if not isinstance(a, Mapping):
                    continue
                tref = str(a.get("table_ref") or "").strip()
                col = str(a.get("col") or "").strip()
                raw_val = a.get("raw")
                val_s = "" if raw_val is None else str(raw_val).strip()
                label = str(a.get("label") or "").strip()
                if not (col and label):
                    continue
                akey = (tref, col, val_s)
                anchors_by_key.pop(akey, None)
                entry: dict[str, Any] = {"col": col, "raw": val_s, "label": label}
                if tref:
                    entry["table_ref"] = tref
                anchors_by_key[akey] = entry

    return {
        "rules": list(reversed(list(rules_by_key.values()))),
        "tables": list(reversed(list(tables_by_ref.values()))),
        "metrics": list(reversed(list(metrics_by_key.values()))),
        "value_anchors": list(reversed(list(anchors_by_key.values()))),
    }


def _compact_dump(data: Any, *, max_chars: int) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(raw) <= max_chars:
        return raw
    return raw[: max(max_chars - 24, 64)] + "...(truncated)"


def _pack_json_list(items: Sequence[Any], *, max_chars: int) -> list[Any]:
    """Keep as many leading items as fit cleanly inside max_chars of valid JSON."""
    if not items:
        return []
    packed: list[Any] = []
    used = 2  # []
    for item in items:
        encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str)
        needed = len(encoded) + (1 if packed else 0)
        if used + needed > max_chars:
            if not packed:
                # Preserve at least a trimmed version of the top-priority item.
                packed.append(_compact_dump(item, max_chars=max(max_chars - 4, 64)))
            break
        packed.append(item)
        used += needed
    return packed


def _build_objects_dossier_json(
    prioritized_objects: Sequence[MaterializedDataObject],
    *,
    max_chars: int,
) -> str:
    """Serialize prioritized DataObjects within max_chars by shrinking preview rows first."""
    if not prioritized_objects:
        return "[]"

    def _serialize_entries(row_cap: int) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for mat in prioritized_objects:
            source_rows: Sequence[Mapping[str, Any]] = (
                mat.display_rows if mat.display_rows else mat.rows
            )
            if row_cap > 0:
                preview_rows, truncated_preview = truncate_rows_preview(
                    source_rows,
                    max_rows=row_cap,
                    max_cell_chars=MAX_TOOL_CELL_CHARS,
                )
            else:
                preview_rows = []
                truncated_preview = bool(source_rows)
            entries.append(
                {
                    "obj_id": mat.meta.obj_id,
                    "source_kind": mat.meta.source_kind,
                    "lane": mat.meta.lane,
                    "yellow_reasons": list(mat.meta.yellow_reasons),
                    "row_count": mat.meta.row_count,
                    "is_truncated": mat.meta.is_truncated,
                    "parent_obj_ids": list(mat.meta.parent_obj_ids),
                    "sql": mat.meta.sql,
                    "columns": [
                        {
                            "key": c.key,
                            "display_name": c.display_name,
                            "unit": c.unit,
                            "additivity": c.additivity,
                            "lane": c.lane,
                        }
                        for c in mat.meta.columns
                    ],
                    "preview_rows": preview_rows,
                    "preview_truncated": truncated_preview,
                }
            )
        return entries

    entries: list[dict[str, Any]] = []
    for row_cap in (MAX_TOOL_PREVIEW_ROWS, 20, 10, 5, 2, 0):
        entries = _serialize_entries(row_cap)
        raw = json.dumps(entries, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(raw) <= max_chars:
            return raw

    packed = _pack_json_list(entries, max_chars=max_chars)
    return json.dumps(packed, ensure_ascii=False, separators=(",", ":"), default=str)


def _prioritize_dossier_objects(
    data_objects: Sequence[MaterializedDataObject],
    report_blocks: Sequence[Mapping[str, Any]],
) -> list[MaterializedDataObject]:
    """Place report-referenced objects and their upstream parents first, then newest objects."""
    by_id = {mat.meta.obj_id: mat for mat in data_objects}
    referenced_ids: list[str] = []
    for block in report_blocks:
        oid = str(block.get("obj_id") or "").strip()
        if oid and oid in by_id and oid not in referenced_ids:
            referenced_ids.append(oid)

    ancestor_ids: set[str] = set()
    queue = list(referenced_ids)
    while queue:
        cur = queue.pop(0)
        mat = by_id.get(cur)
        if mat is None:
            continue
        for pid in mat.meta.parent_obj_ids:
            if pid in by_id and pid not in referenced_ids and pid not in ancestor_ids:
                ancestor_ids.add(pid)
                queue.append(pid)

    ordered: list[MaterializedDataObject] = [by_id[oid] for oid in referenced_ids]
    seen = set(referenced_ids)
    for mat in reversed(data_objects):
        if mat.meta.obj_id in ancestor_ids and mat.meta.obj_id not in seen:
            ordered.append(mat)
            seen.add(mat.meta.obj_id)
    for mat in reversed(data_objects):
        if mat.meta.obj_id not in seen:
            ordered.append(mat)
            seen.add(mat.meta.obj_id)
    return ordered


def build_judge_dossier(
    *,
    question: str,
    reference_date: date,
    ask_reply: str | None,
    semantic_evidence: Mapping[str, Any],
    data_objects: Sequence[MaterializedDataObject],
    draft_answer: str,
    report_blocks: Sequence[Mapping[str, Any]],
) -> str:
    """Assemble the clean 4-part structured evidence dossier for Self-Judge."""
    part1 = [
        f"- 原始提问：{question.strip()}",
        f"- 基准日期（Asia/Shanghai）：{reference_date.isoformat()}",
    ]
    if ask_reply and ask_reply.strip():
        part1.append(f"- 用户在大纲确认中的补充要求：{ask_reply.strip()}")

    prioritized_objects = _prioritize_dossier_objects(data_objects, report_blocks)
    objects_json = _build_objects_dossier_json(
        prioritized_objects,
        max_chars=MAX_DOSSIER_OBJECTS_CHARS,
    )

    semantic_sections: dict[str, Any] = {
        "rules": _pack_json_list(
            list(semantic_evidence.get("rules") or ()),
            max_chars=MAX_DOSSIER_RULES_CHARS,
        ),
        "tables": _pack_json_list(
            list(semantic_evidence.get("tables") or ()),
            max_chars=MAX_DOSSIER_TABLES_CHARS,
        ),
        "metrics": _pack_json_list(
            list(semantic_evidence.get("metrics") or ()),
            max_chars=MAX_DOSSIER_METRICS_CHARS,
        ),
    }
    packed_anchors = _pack_json_list(
        list(semantic_evidence.get("value_anchors") or ()),
        max_chars=MAX_DOSSIER_ANCHORS_CHARS,
    )
    if packed_anchors:
        semantic_sections["value_anchors"] = packed_anchors
    semantic_json = json.dumps(
        semantic_sections, ensure_ascii=False, separators=(",", ":"), default=str
    )

    draft_clipped = (
        draft_answer
        if len(draft_answer) <= MAX_DOSSIER_DRAFT_CHARS
        else draft_answer[: MAX_DOSSIER_DRAFT_CHARS - 20] + "...(truncated)"
    )

    return (
        "## 卷宗 1：原题与确认上下文\n"
        + "\n".join(part1)
        + "\n\n## 卷宗 2：本轮召回的权威语义口径、规则与水位线\n"
        + semantic_json
        + "\n\n## 卷宗 3：本轮真实执行的数据对象证据（SQL + 表头 + 预览行）\n"
        + objects_json
        + "\n\n## 卷宗 4：主大脑报告草稿与图表声明\n"
        + f"### 报告正文草稿\n{draft_clipped}\n\n"
        + "### 图表/报告块声明\n"
        + _compact_dump(list(report_blocks), max_chars=6_000)
    )


def build_judge_revision_prompt(review: JudgeReview, *, max_steps: int = 5) -> str:
    """Build synthetic revision instructions fed back to the main brain (<= max_steps)."""
    high_issues = [i for i in review.issues if i.severity == "high"]
    lines = [
        f"{JUDGE_REVISION_PREFIX} 独立审稿裁判发现以下高危问题，"
        f"请立即修正（本轮返工最多 {max_steps} 步）："
    ]
    for idx, issue in enumerate(high_issues, start=1):
        sug = f"；修正建议：{issue.suggestion}" if issue.suggestion else ""
        lines.append(f"{idx}. [{issue.category}] {issue.finding}{sug}")
    lines.append(
        "- 若涉及 SQL 漏过滤条件或口径偏差，请先重新查询产出新 DataObject；"
        "若已有可视化报告块且数据已变更，请重新调用一次 `render_report_block` 整体替换旧图表；"
        "随后输出修正后的最终中文分析报告（不再调用 `ask_user`）。"
    )
    return "\n".join(lines)


def _accumulate_usage(acc: list[int], usage: TokenUsage) -> None:
    acc[0] += usage.prompt_tokens or 0
    acc[1] += usage.completion_tokens or 0
    acc[2] += usage.total_tokens or ((usage.prompt_tokens or 0) + (usage.completion_tokens or 0))


async def _call_judge_with_tool_choice_fallback(
    router: ModelRouter,
    messages: Sequence[ChatMessage],
) -> Any:
    """Force submit_judge_verdict via judge role, falling back across vendor tool_choice forms."""
    choices_to_try: tuple[ToolChoice, ...] = (
        {"type": "function", "function": {"name": "submit_judge_verdict"}},
        "required",
        "auto",
    )
    last_exc: LlmError | None = None
    for idx, tc in enumerate(choices_to_try):
        try:
            # Leave max_tokens unset so thinking/reasoning models are not truncated before
            # emitting the submit_judge_verdict tool call on large multi-chart dossiers.
            return await router.complete(
                "judge",
                messages,
                tools=(SUBMIT_JUDGE_VERDICT_TOOL_DEFINITION,),
                tool_choice=tc,
                temperature=0.0,
            )
        except LlmError as exc:
            last_exc = exc
            if (
                exc.status_code in (400, 422)
                and not exc.retryable
                and idx + 1 < len(choices_to_try)
            ):
                logger.info(
                    "judge.tool_choice_fallback",
                    rejected_tool_choice=str(tc),
                    next_tool_choice=str(choices_to_try[idx + 1]),
                )
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _parse_verdict_from_response(
    message: ChatMessage,
    *,
    finish_reason: str | None = None,
) -> tuple[_JudgeVerdictInput | None, str | None, str | None]:
    """Extract and validate submit_judge_verdict arguments.

    Returns (parsed_verdict, error_detail, matched_tool_call_id).
    """
    matched_tc = next(
        (tc for tc in message.tool_calls if tc.name == "submit_judge_verdict"),
        None,
    )
    if matched_tc is None:
        if finish_reason == "length":
            return None, "裁判输出触达长度上限被截断，未完成 submit_judge_verdict 工具调用", None
        return None, "未调用 `submit_judge_verdict` 工具提交结构化审稿结果", None
    try:
        raw_obj = json.loads(matched_tc.arguments)
    except json.JSONDecodeError as exc:
        return None, f"工具参数不是合法 JSON: {exc.msg}", matched_tc.id
    if not isinstance(raw_obj, Mapping):
        return None, "工具参数必须为 JSON 对象", matched_tc.id
    try:
        parsed = _JudgeVerdictInput.model_validate(raw_obj)
    except ValidationError as exc:
        errs = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        return None, f"工具参数不符合 Schema 校验: {errs}", matched_tc.id
    return parsed, None, matched_tc.id


async def run_self_judge(
    *,
    router: ModelRouter,
    question: str,
    reference_date: date,
    ask_reply: str | None,
    semantic_evidence: Mapping[str, Any],
    data_objects: Sequence[MaterializedDataObject],
    draft_answer: str,
    report_blocks: Sequence[Mapping[str, Any]],
) -> tuple[JudgeReview, TokenUsage]:
    """Run fresh-context Function Calling Self-Judge with 1 format retry and fail-open guard."""
    dossier = build_judge_dossier(
        question=question,
        reference_date=reference_date,
        ask_reply=ask_reply,
        semantic_evidence=semantic_evidence,
        data_objects=data_objects,
        draft_answer=draft_answer,
        report_blocks=report_blocks,
    )
    judge_messages: list[ChatMessage] = [
        ChatMessage(role="system", content=_JUDGE_SYSTEM_PROMPT),
        ChatMessage(role="user", content=dossier),
    ]
    usage_totals = [0, 0, 0]
    judge_model = router.client_for("judge").model_name
    last_error = ""

    for attempt in range(2):
        try:
            resp = await _call_judge_with_tool_choice_fallback(router, judge_messages)
        except Exception as exc:
            logger.warning("judge.degraded", model=judge_model, error=str(exc))
            return (
                JudgeReview(
                    status="degraded",
                    model=judge_model,
                    summary="独立审稿暂不可用（模型调用失败），已保留经 0-Token 核查的报告内容",
                    error_message=str(exc),
                ),
                TokenUsage(
                    prompt_tokens=usage_totals[0],
                    completion_tokens=usage_totals[1],
                    total_tokens=usage_totals[2],
                ),
            )

        judge_model = resp.model or judge_model
        _accumulate_usage(usage_totals, resp.usage)
        parsed, err_detail, matched_tc_id = _parse_verdict_from_response(
            resp.message,
            finish_reason=resp.finish_reason,
        )
        if parsed is not None:
            issues = tuple(
                JudgeIssue(
                    category=item.category.strip(),
                    severity=item.severity,
                    finding=item.finding.strip(),
                    suggestion=item.suggestion.strip(),
                )
                for item in parsed.issues
            )
            has_high = any(i.severity == "high" for i in issues)
            status: JudgeVerdictStatus
            if has_high:
                status = "revise"
            elif issues:
                status = "caveat_only"
            else:
                status = "pass"
            if status == "pass":
                default_summary = "独立审稿已通过，未发现口径与证据链硬错"
            elif status == "revise":
                default_summary = "独立审稿发现高危问题，建议返工修正"
            else:
                default_summary = "独立审稿提供补充核查提示"
            return (
                JudgeReview(
                    status=status,
                    model=judge_model,
                    issues=issues,
                    revised=False,
                    revision_steps=0,
                    summary=parsed.summary.strip() or default_summary,
                ),
                TokenUsage(
                    prompt_tokens=usage_totals[0],
                    completion_tokens=usage_totals[1],
                    total_tokens=usage_totals[2],
                ),
            )

        last_error = err_detail or "裁判响应解析失败"
        if attempt == 0:
            logger.warning(
                "judge.length_retry" if resp.finish_reason == "length" else "judge.format_retry",
                model=judge_model,
                finish_reason=resp.finish_reason,
                reason=last_error,
            )
            judge_messages.append(resp.message)
            if matched_tc_id is not None:
                # Close every tool call emitted so next turn obeys OpenAI protocol strictly.
                for tc in resp.message.tool_calls:
                    content = (
                        json.dumps(
                            {
                                "status": "validation_error",
                                "error": f"{last_error}。请立即重新调用 submit_judge_verdict。",
                            },
                            ensure_ascii=False,
                        )
                        if tc.id == matched_tc_id
                        else json.dumps({"status": "ignored"}, ensure_ascii=False)
                    )
                    judge_messages.append(
                        ChatMessage(
                            role="tool",
                            tool_call_id=tc.id,
                            name=tc.name,
                            content=content,
                        )
                    )
            else:
                if resp.message.tool_calls:
                    for tc in resp.message.tool_calls:
                        judge_messages.append(
                            ChatMessage(
                                role="tool",
                                tool_call_id=tc.id,
                                name=tc.name,
                                content=json.dumps(
                                    {"status": "error", "error": "只允许调用 submit_judge_verdict"},
                                    ensure_ascii=False,
                                ),
                            )
                        )
                judge_messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            f"上一次回复未通过格式校验（{last_error}）。"
                            "请直接调用 `submit_judge_verdict` 工具提交符合 Schema 的审稿结论。"
                        ),
                    )
                )

    return (
        JudgeReview(
            status="degraded",
            model=judge_model,
            summary="独立审稿解析异常，已保留经 0-Token 核查的报告内容",
            error_message=last_error,
        ),
        TokenUsage(
            prompt_tokens=usage_totals[0],
            completion_tokens=usage_totals[1],
            total_tokens=usage_totals[2],
        ),
    )
