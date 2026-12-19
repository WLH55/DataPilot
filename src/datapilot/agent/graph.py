"""LangGraph StateGraph orchestration kernel for the business-agnostic DataPilot agent.

All graph state stays strictly JSON/ormsgpack-serializable; runtime services and the
optional streaming event emitter are bound via closures and a per-task ContextVar.
"""

from __future__ import annotations

import inspect
import json
import re
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from pydantic import ValidationError

from datapilot.agent.brakes import (
    evaluate_sql_retry_brake,
    evaluate_step_brake,
    evaluate_tool_call_brake,
    evaluate_tool_error_brake,
)
from datapilot.agent.context import ContextCompactor
from datapilot.agent.judge import VerificationPipeline
from datapilot.agent.prompt import PromptComposer
from datapilot.agent.reconcile import reconcile_dangling_tool_calls
from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentGraphState,
    AnalysisOutline,
    AskUserDecision,
    EntityExtractor,
    OutlineDecision,
    ProtectedWorkingMemory,
    RequestedMode,
    ResolvedMode,
    ToolRuntimeDeps,
)
from datapilot.agent.tools import (
    ALL_ATOMIC_TOOLS,
    AgentToolExecutor,
    build_openai_tool_schemas,
)
from datapilot.core.errors import (
    DataPilotError,
    FailClosedError,
    RecoverableToolError,
    RetryableTransientError,
)
from datapilot.core.policy import DEEP_POLICY, FAST_POLICY, HarnessPolicy
from datapilot.core.security import UserContext
from datapilot.llm.config import ModelRole
from datapilot.memory.models import LineageStatus, ResolvedPreference, ensure_aware_datetime
from datapilot.memory.preferences import resolve_preferences
from datapilot.semantic.models import AnswerabilityResult
from datapilot.semantic.skills import SkillDefinition, SkillKind

type EventEmitter = Callable[[AgentEvent], None]
type ModeClassifier = Callable[[str], Awaitable[ResolvedMode] | ResolvedMode]

DEFAULT_MAX_OUTLINE_REVISIONS = 3
BRAKE_MAX_OUTLINE_REVISIONS = "MAX_OUTLINE_REVISIONS_EXCEEDED"

_ACTIVE_EVENT_EMITTER: ContextVar[EventEmitter | None] = ContextVar(
    "datapilot_agent_event_emitter",
    default=None,
)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_DEEP_ZH_KEYWORDS: tuple[str, ...] = (
    "为什么",
    "为何",
    "原因",
    "根因",
    "归因",
    "分析报告",
    "深度分析",
    "深入分析",
    "深入拆解",
    "全面分析",
    "对比分析",
    "多维拆解",
    "多维度",
    "复盘",
    "诊断",
    "异动",
    "暴跌",
    "骤降",
    "异常下降",
    "异常上涨",
    "排查",
    "拆解一下",
    "出份报告",
    "写一份报告",
    "生成报告",
)
_DEEP_EN_PATTERN = re.compile(
    r"\b(?:why|root\s+cause|attribution|deep\s+dive|analysis\s+report|"
    r"comprehensive\s+report|full\s+report|diagnos(?:e|tic|is)|investigate|"
    r"breakdown\s+analysis|multi[- ]dimensional|postmortem|anomaly)\b",
    re.IGNORECASE,
)

_OUTLINE_SYSTEM_PROMPT = (
    "You are DataPilot's analysis planner. Using ONLY the grounded tables, metrics, "
    "business rules, events, and optional user feedback provided below, output a concise "
    "JSON object matching:\n"
    "{\n"
    '  "objective": "concise analytical objective",\n'
    '  "planned_steps": ["step 1", "step 2"],\n'
    '  "target_tables": ["table_fqn"],\n'
    '  "target_metrics": ["metric_name"],\n'
    '  "planned_charts": ["line", "bar"],\n'
    '  "caveats": ["retrieved business rule or event caveat"]\n'
    "}\n"
    "Output strict JSON only without extra commentary. Never invent tables or metrics."
)


def _matches_deep_heuristic(question: str) -> bool:
    cleaned = question.strip()
    if any(keyword in cleaned for keyword in _DEEP_ZH_KEYWORDS):
        return True
    return bool(_DEEP_EN_PATTERN.search(cleaned))


async def _resolve_mode_with_reason(
    requested_mode: RequestedMode,
    question: str,
    *,
    mode_classifier: ModeClassifier | None = None,
) -> tuple[HarnessPolicy, str]:
    if requested_mode == "fast":
        return FAST_POLICY, "explicit_fast"
    if requested_mode == "deep":
        return DEEP_POLICY, "explicit_deep"
    if _matches_deep_heuristic(question):
        return DEEP_POLICY, "auto_heuristic_deep"
    if mode_classifier is not None:
        try:
            classified = mode_classifier(question)
            if inspect.isawaitable(classified):
                classified = await classified
        except (DataPilotError, TimeoutError, ConnectionError, OSError, RuntimeError, ValueError):
            return FAST_POLICY, "auto_classifier_fallback_fast"
        if classified == "deep":
            return DEEP_POLICY, "auto_classifier_deep"
        if classified == "fast":
            return FAST_POLICY, "auto_classifier_fast"
        raise ValueError(f"Mode classifier returned invalid mode: {classified!r}")
    return FAST_POLICY, "auto_heuristic_fast"


async def resolve_mode(
    requested_mode: RequestedMode,
    question: str,
    *,
    mode_classifier: ModeClassifier | None = None,
) -> HarnessPolicy:
    """Resolve requested mode into immutable FAST_POLICY or DEEP_POLICY."""
    policy, _ = await _resolve_mode_with_reason(
        requested_mode, question, mode_classifier=mode_classifier
    )
    return policy


def _emit_event(
    events_log: list[dict[str, Any]],
    *,
    event_type: AgentEventType,
    trace_id: str,
    session_id: str,
    step: int,
    payload: Mapping[str, Any],
) -> AgentEvent:
    event = AgentEvent(
        event_type=event_type,
        trace_id=trace_id,
        session_id=session_id,
        step=step,
        payload=dict(payload),
    )
    events_log.append(event.model_dump(mode="json"))
    emitter = _ACTIVE_EVENT_EMITTER.get()
    if emitter is not None:
        emitter(event)
    return event


def _parse_reference_time(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    return ensure_aware_datetime(datetime.fromisoformat(text))


def _is_table_authorized(table_fqn: str, user_context: UserContext) -> bool:
    normalized = table_fqn.strip().lower()
    if not normalized:
        return False
    if user_context.get_table_grant(normalized) is not None:
        return True
    parts = normalized.split(".")
    return len(parts) == 2 and user_context.get_table_grant(parts[1]) is not None


def _apply_local_turn_staleness(
    working_memory: ProtectedWorkingMemory,
    *,
    now: datetime | None,
) -> ProtectedWorkingMemory:
    """Fallback staleness evaluation with downstream DAG cascade when LineageManager is absent."""
    if not working_memory.data_objects:
        return working_memory
    check_now = ensure_aware_datetime(now) if now is not None else datetime.now(UTC)
    statuses = dict(working_memory.lineage_statuses)
    reasons = dict(working_memory.lineage_stale_reasons)
    changed = False

    dependents: dict[str, list[str]] = defaultdict(list)
    for obj in working_memory.data_objects:
        for upstream in obj.upstream_ids:
            dependents[upstream].append(obj.obj_id)
        if statuses.get(obj.obj_id, LineageStatus.ACTIVE) is not LineageStatus.ACTIVE:
            continue
        created = ensure_aware_datetime(obj.created_at)
        if check_now - created >= timedelta(hours=24):
            statuses[obj.obj_id] = LineageStatus.EXPIRED
            reasons[obj.obj_id] = "ttl_expired"
            changed = True
        elif created.astimezone(UTC).date() != check_now.astimezone(UTC).date():
            statuses[obj.obj_id] = LineageStatus.STALE
            reasons[obj.obj_id] = "cross_day"
            changed = True

    queue: deque[str] = deque(
        obj.obj_id
        for obj in working_memory.data_objects
        if statuses.get(obj.obj_id, LineageStatus.ACTIVE) is not LineageStatus.ACTIVE
    )
    visited: set[str] = set(queue)
    while queue:
        src = queue.popleft()
        for child in dependents.get(src, ()):
            if statuses.get(child, LineageStatus.ACTIVE) is LineageStatus.ACTIVE:
                statuses[child] = LineageStatus.STALE
                reasons[child] = f"upstream_stale:{src}"
                changed = True
            if child not in visited:
                visited.add(child)
                queue.append(child)

    if not changed:
        return working_memory
    return working_memory.model_copy(
        update={"lineage_statuses": statuses, "lineage_stale_reasons": reasons}
    )


def _format_unanswerable_refusal(answerability: AnswerabilityResult) -> str:
    missing = "、".join(answerability.missing_entities)
    if missing:
        return (
            f"当前语义目录与已授权数据资产中未找到与以下实体对应的定义或数据：{missing}。"
            "为保证口径严谨性，本次不执行数仓查询或猜测指标，请确认业务实体名称或完善语义目录后重试。"
        )
    reason = answerability.reason.strip()
    suffix = f"（原因：{reason}）" if reason else ""
    return (
        f"当前语义目录中未匹配到可回答该问题的已授权表或指标定义{suffix}。"
        "本次不执行数仓查询，请明确需要查询的指标、维度或业务域后重试。"
    )


def _format_fail_closed_refusal(error_code: str | None, error_message: str | None) -> str:
    code = error_code or "FAIL_CLOSED"
    detail = (error_message or "触发安全或权限拦截策略。").strip()
    return f"因安全与权限约束限制，本次请求已终止（错误码：{code}）：{detail}"


def _format_brake_refusal(
    brake_code: str,
    brake_reason: str,
    *,
    last_error_code: str | None = None,
    last_error_message: str | None = None,
) -> str:
    if last_error_code or last_error_message:
        constraint = f"{last_error_code or ''}: {last_error_message or ''}".strip(": ")
        return (
            f"执行已触发安全停机护栏（{brake_code}），且存在未解决的约束：{constraint}。"
            "为避免猜测或死循环，本次分析已终止，请调整查询条件或补充缺失信息后重试。"
        )
    return (
        f"执行已触发安全停机护栏（{brake_code}：{brake_reason}），当前尚未获取可用于作答的有效数据。"
        "为保证结论可靠，本次分析已终止，请缩小范围或补充条件后重试。"
    )


def _coerce_str_tuple(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        text = raw.strip()
        return (text,) if text else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items: list[str] = []
        for entry in raw:
            if entry is None:
                continue
            text = str(entry).strip()
            if text and text not in items:
                items.append(text)
        return tuple(items)
    return ()


def _build_fallback_outline(
    question: str,
    working_memory: ProtectedWorkingMemory,
    *,
    feedback: str = "",
) -> AnalysisOutline:
    tables = tuple(tbl.table_fqn for tbl in working_memory.tables)
    metrics = tuple(metric.name for metric in working_memory.metrics)
    caveats_list: list[str] = [
        f"{rule.name}: {rule.rule_body}" for rule in working_memory.rules if rule.status == "active"
    ]
    caveats_list.extend(
        f"业务事件 {event.title}: {event.description or event.event_key}"
        for event in working_memory.events
        if event.status == "active"
    )
    if working_memory.missing_entities:
        caveats_list.append(
            f"未覆盖实体（仅披露不猜测）：{', '.join(working_memory.missing_entities)}"
        )
    steps: list[str] = [
        "核对已检索表结构、认证指标口径与有效分区条件",
        "查询核心指标趋势及关键维度拆解，定位主要变化贡献",
        "结合重叠业务事件与规则约束复核结论，并输出可视化图表与验证报告",
    ]
    clean_feedback = feedback.strip()
    if clean_feedback:
        steps.append(f"结合用户修订反馈重点补充：{clean_feedback}")
    return AnalysisOutline(
        objective=question.strip(),
        planned_steps=tuple(steps),
        target_tables=tables,
        target_metrics=metrics,
        planned_charts=("line", "bar", "table"),
        caveats=tuple(caveats_list),
    )


def _parse_outline_response(
    raw_content: str,
    *,
    question: str,
    working_memory: ProtectedWorkingMemory,
    feedback: str = "",
) -> AnalysisOutline:
    fallback = _build_fallback_outline(question, working_memory, feedback=feedback)
    stripped = raw_content.strip()
    if not stripped:
        return fallback
    fenced = _CODE_FENCE_RE.match(stripped)
    candidate = fenced.group(1) if fenced else stripped
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return fallback
    if not isinstance(parsed, Mapping):
        return fallback

    objective = str(parsed.get("objective") or "").strip() or fallback.objective
    planned_steps = _coerce_str_tuple(parsed.get("planned_steps")) or fallback.planned_steps
    target_tables = _coerce_str_tuple(parsed.get("target_tables")) or fallback.target_tables
    target_metrics = _coerce_str_tuple(parsed.get("target_metrics")) or fallback.target_metrics
    planned_charts = _coerce_str_tuple(parsed.get("planned_charts")) or fallback.planned_charts
    parsed_caveats = _coerce_str_tuple(parsed.get("caveats"))
    merged_caveats = tuple(dict.fromkeys((*parsed_caveats, *fallback.caveats)))
    try:
        return AnalysisOutline(
            objective=objective,
            planned_steps=planned_steps,
            target_tables=target_tables,
            target_metrics=target_metrics,
            planned_charts=planned_charts,
            caveats=merged_caveats,
        )
    except ValidationError:
        return fallback


def _build_outline_prompt_messages(
    question: str,
    working_memory: ProtectedWorkingMemory,
    *,
    skill_catalog: Sequence[SkillDefinition],
    previous_outline: Mapping[str, Any] | None,
    feedback: str,
) -> list[dict[str, str]]:
    sections: list[str] = [f"User question:\n{question.strip()}"]
    if working_memory.tables:
        table_lines = [
            f"- {tbl.table_fqn} ({tbl.display_name or tbl.table_role}): "
            + ", ".join(col.column_name for col in tbl.columns[:12])
            for tbl in working_memory.tables
        ]
        sections.append("Retrieved tables:\n" + "\n".join(table_lines))
    if working_memory.metrics:
        metric_lines = [
            f"- {m.name} ({m.display_name or m.name}, {m.additivity.value}): {m.expression}"
            for m in working_memory.metrics
        ]
        sections.append("Certified metrics:\n" + "\n".join(metric_lines))
    if working_memory.rules:
        rule_lines = [
            f"- [{r.severity}] {r.name}: {r.rule_body}"
            for r in working_memory.rules
            if r.status == "active"
        ]
        if rule_lines:
            sections.append("Active business rules:\n" + "\n".join(rule_lines))
    if working_memory.events:
        event_lines = [
            f"- {e.title} ({e.start_time.isoformat()}): {e.description or e.event_key}"
            for e in working_memory.events
            if e.status == "active"
        ]
        if event_lines:
            sections.append("Overlapping events:\n" + "\n".join(event_lines))
    if working_memory.missing_entities:
        sections.append("Missing entities:\n" + ", ".join(working_memory.missing_entities))
    if skill_catalog:
        skill_lines = [f"- {s.skill_key} [{s.kind.value}]: {s.name}" for s in skill_catalog[:10]]
        sections.append("Available skills:\n" + "\n".join(skill_lines))
    if previous_outline:
        sections.append(
            "Previous outline:\n" + json.dumps(dict(previous_outline), ensure_ascii=False)
        )
    if feedback.strip():
        sections.append(f"User revision feedback (MUST incorporate):\n{feedback.strip()}")
    return [
        {"role": "system", "content": _OUTLINE_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def _append_approved_outline_exchange(
    messages: list[dict[str, Any]],
    outline_dict: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    if not outline_dict:
        return messages
    updated = list(messages)
    updated.append(
        {
            "role": "assistant",
            "content": (
                "已拟定分析大纲如下：\n" + json.dumps(dict(outline_dict), ensure_ascii=False)
            ),
        }
    )
    updated.append(
        {
            "role": "user",
            "content": (
                "已确认上述分析大纲，请直接基于已检索的语义上下文执行分析，不要重复初始检索。"
            ),
        }
    )
    return updated


def _extract_pending_tool_calls(
    messages: Sequence[Mapping[str, Any]],
) -> list[tuple[str, str, str]]:
    """Return unanswered (call_id, tool_name, arguments_json) for the latest assistant turn."""
    answered_ids: set[str] = set()
    idx = len(messages) - 1
    while idx >= 0 and messages[idx].get("role") == "tool":
        raw_id = messages[idx].get("tool_call_id")
        if raw_id is not None and str(raw_id).strip():
            answered_ids.add(str(raw_id).strip())
        idx -= 1
    if idx < 0 or messages[idx].get("role") != "assistant":
        return []
    raw_calls = messages[idx].get("tool_calls")
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, (str, bytes)):
        return []
    pending: list[tuple[str, str, str]] = []
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        raw_id = item.get("id")
        call_id = str(raw_id).strip() if raw_id is not None else ""
        if not call_id or call_id in answered_ids:
            continue
        fn = item.get("function")
        if isinstance(fn, Mapping):
            tool_name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
        else:
            tool_name = str(item.get("name") or "").strip()
            raw_args = item.get("arguments")
        args_json = (
            raw_args
            if isinstance(raw_args, str)
            else json.dumps(raw_args if raw_args is not None else {}, ensure_ascii=False)
        )
        pending.append((call_id, tool_name, args_json))
    return pending


def _collect_object_previews(
    deps: ToolRuntimeDeps,
    working_memory: ProtectedWorkingMemory,
) -> dict[str, str]:
    previews: dict[str, str] = {}
    for obj in working_memory.active_data_objects():
        try:
            previews[obj.obj_id] = deps.data_executor.format_grounded_fallback_summary(
                (obj,), max_rows=10
            )
        except (DataPilotError, OSError, ValueError):
            continue
    return previews


def build_agent_graph(
    deps: ToolRuntimeDeps,
    *,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    prompt_composer: PromptComposer | None = None,
    context_compactor: ContextCompactor | None = None,
    tool_executor: AgentToolExecutor | None = None,
    verification_pipeline: VerificationPipeline | None = None,
    mode_classifier: ModeClassifier | None = None,
    entity_extractor: EntityExtractor | None = None,
    max_outline_revisions: int = DEFAULT_MAX_OUTLINE_REVISIONS,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the resumable LangGraph StateGraph bound to injected runtime services."""
    if max_outline_revisions < 0:
        raise ValueError("max_outline_revisions must be non-negative.")

    saver: BaseCheckpointSaver[Any] = checkpointer if checkpointer is not None else InMemorySaver()
    composer = prompt_composer if prompt_composer is not None else PromptComposer()
    compactor = (
        context_compactor
        if context_compactor is not None
        else ContextCompactor(token_counter=deps.token_counter)
    )
    executor = tool_executor if tool_executor is not None else AgentToolExecutor(deps)
    verifier = (
        verification_pipeline
        if verification_pipeline is not None
        else VerificationPipeline(deps.llm_router, deps.data_executor)
    )

    async def _fetch_skill_catalog(user_context: UserContext) -> list[SkillDefinition]:
        if deps.skill_registry is None:
            return []
        return await deps.skill_registry.list_skills(
            user_id=user_context.user_id,
            department_id=user_context.dept_id,
        )

    async def _prepare_turn(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        question = state["question"]
        requested_mode: RequestedMode = state.get("requested_mode", "auto")
        user_context = UserContext.model_validate(state["user_context"])
        current_instructions = dict(state.get("current_instructions") or {})
        ref_time = _parse_reference_time(state.get("reference_time"))
        events: list[dict[str, Any]] = list(state.get("events") or [])

        # 1. Crash-safe reconciliation BEFORE any LLM call.
        prior_messages = reconcile_dangling_tool_calls(state.get("messages") or ())

        # 2. Explicit-first Fast/Deep mode selection + lightweight auto router.
        policy, mode_reason = await _resolve_mode_with_reason(
            requested_mode, question, mode_classifier=mode_classifier
        )
        _emit_event(
            events,
            event_type=AgentEventType.MODE_SELECTED,
            trace_id=trace_id,
            session_id=session_id,
            step=0,
            payload={
                "requested_mode": requested_mode,
                "resolved_mode": policy.mode,
                "reason": mode_reason,
                "max_steps": policy.max_steps,
                "require_outline_approval": policy.require_outline_approval,
                "enable_self_judge": policy.enable_self_judge,
            },
        )

        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        retrieved_tables = {tbl.table_fqn.strip().lower() for tbl in working_memory.tables} | {
            name.strip().lower() for name in working_memory.table_specs
        }
        visible_tables = tuple(
            name
            for name in working_memory.visible_tables
            if _is_table_authorized(name, user_context) and name.strip().lower() in retrieved_tables
        )
        if visible_tables != working_memory.visible_tables:
            working_memory = working_memory.model_copy(update={"visible_tables": visible_tables})

        # 3. Load and resolve scoped active preferences.
        try:
            resolved_prefs: list[ResolvedPreference]
            if deps.preference_manager is not None:
                resolved_prefs = await deps.preference_manager.load_active_preferences(
                    user_context.user_id,
                    user_context.dept_id,
                    current_instructions=current_instructions or None,
                    now=ref_time,
                )
            elif current_instructions:
                resolved_prefs = resolve_preferences((), current_instructions=current_instructions)
            else:
                resolved_prefs = []
        except FailClosedError as exc:
            refusal_text = _format_fail_closed_refusal(exc.code, exc.message)
            messages = [
                *prior_messages,
                {"role": "user", "content": question},
                {"role": "assistant", "content": refusal_text},
            ]
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "status": "refused",
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": exc.code,
                    "charts_count": 0,
                },
            )
            return {
                "resolved_mode": policy.mode,
                "messages": messages,
                "working_memory": working_memory.to_state_dict(),
                "events": events,
                "answer_text": refusal_text,
                "grounding_passed": False,
                "judge_status": "skipped",
                "status": "refused",
                "error_code": exc.code,
                "error_message": exc.message,
            }

        working_memory = working_memory.model_copy(
            update={"active_preferences": tuple(resolved_prefs)}
        )

        # 4. Deterministic turn-start lineage staleness evaluation (24h TTL + cross-day).
        if deps.lineage_manager is not None:
            await deps.lineage_manager.apply_invalidation(
                session_id,
                changed_obj_ids=(),
                now=ref_time,
                mark_cross_day_stale=True,
            )
            lineage_records = await deps.lineage_manager.list_session_objects(session_id)
            working_memory = working_memory.with_lineage_records(lineage_records)
        else:
            working_memory = _apply_local_turn_staleness(working_memory, now=ref_time)

        # 5. Pre-loop Fail-Closed answerability gate.
        try:
            answerability = await deps.retriever.check_answerable(
                question,
                entity_extractor=entity_extractor,
            )
        except FailClosedError as exc:
            answerability = AnswerabilityResult(
                answerable=False,
                coverage=0.0,
                reason=exc.message,
            )
            _emit_event(
                events,
                event_type=AgentEventType.ANSWERABLE_CHECKED,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "answerable": False,
                    "coverage": 0.0,
                    "required_entities": [],
                    "covered_entities": [],
                    "missing_entities": [],
                    "reason": exc.message,
                },
            )
            refusal_text = _format_fail_closed_refusal(exc.code, exc.message)
            messages = [
                *prior_messages,
                {"role": "user", "content": question},
                {"role": "assistant", "content": refusal_text},
            ]
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "status": "refused",
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": exc.code,
                    "charts_count": 0,
                },
            )
            return {
                "resolved_mode": policy.mode,
                "messages": messages,
                "working_memory": working_memory.to_state_dict(),
                "events": events,
                "answerable": False,
                "answerable_coverage": 0.0,
                "answerable_reason": exc.message,
                "answer_text": refusal_text,
                "grounding_passed": False,
                "judge_status": "skipped",
                "status": "refused",
                "error_code": exc.code,
                "error_message": exc.message,
            }

        _emit_event(
            events,
            event_type=AgentEventType.ANSWERABLE_CHECKED,
            trace_id=trace_id,
            session_id=session_id,
            step=0,
            payload={
                "answerable": answerability.answerable,
                "coverage": answerability.coverage,
                "required_entities": list(answerability.required_entities),
                "covered_entities": list(answerability.covered_entities),
                "missing_entities": list(answerability.missing_entities),
                "reason": answerability.reason,
            },
        )

        working_memory = working_memory.model_copy(
            update={"missing_entities": answerability.missing_entities}
        )
        messages = [*prior_messages, {"role": "user", "content": question}]

        is_unanswerable = (not answerability.answerable) and answerability.coverage <= 0.0
        if is_unanswerable:
            refusal_text = _format_unanswerable_refusal(answerability)
            messages.append({"role": "assistant", "content": refusal_text})
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "status": "refused",
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": "UNANSWERABLE_DOMAIN",
                    "charts_count": 0,
                },
            )
            return {
                "resolved_mode": policy.mode,
                "messages": messages,
                "working_memory": working_memory.to_state_dict(),
                "events": events,
                "answerable": False,
                "answerable_coverage": answerability.coverage,
                "answerable_reason": answerability.reason,
                "answer_text": refusal_text,
                "grounding_passed": False,
                "judge_status": "skipped",
                "status": "refused",
                "error_code": "UNANSWERABLE_DOMAIN",
                "error_message": answerability.reason or "No semantic catalog coverage.",
            }

        return {
            "resolved_mode": policy.mode,
            "messages": messages,
            "working_memory": working_memory.to_state_dict(),
            "events": events,
            "answerable": answerability.answerable,
            "answerable_coverage": answerability.coverage,
            "answerable_reason": answerability.reason,
            "status": "ok",
        }

    def _route_after_prepare(state: AgentGraphState) -> str:
        if state.get("status") == "refused":
            return END
        policy = DEEP_POLICY if state.get("resolved_mode") == "deep" else FAST_POLICY
        if policy.require_outline_approval and not state.get("outline_approved", False):
            return "outline_ground"
        return "react_model"

    async def _outline_ground(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        question = state["question"]
        user_context = UserContext.model_validate(state["user_context"])
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        ref_time = _parse_reference_time(state.get("reference_time"))
        events: list[dict[str, Any]] = list(state.get("events") or [])

        outcome = await executor.execute_tool(
            tool_name="retrieve_context",
            arguments={"query": question},
            user_context=user_context,
            policy=DEEP_POLICY,
            session_id=session_id,
            trace_id=trace_id,
            step_index=0,
            working_memory=working_memory,
            now=ref_time,
        )
        _emit_event(
            events,
            event_type=AgentEventType.TOOL_CALLED,
            trace_id=trace_id,
            session_id=session_id,
            step=0,
            payload={
                "tool_name": outcome.tool_name,
                "ok": outcome.ok,
                "error_kind": outcome.error_kind,
                "error_code": outcome.error_code,
                "source": "outline_ground",
            },
        )
        if outcome.error_kind == "fail_closed":
            refusal_text = _format_fail_closed_refusal(outcome.error_code, outcome.error_message)
            messages = [
                *list(state.get("messages") or []),
                {"role": "assistant", "content": refusal_text},
            ]
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "status": "refused",
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": outcome.error_code,
                    "charts_count": 0,
                },
            )
            return {
                "working_memory": outcome.working_memory.to_state_dict(),
                "messages": messages,
                "events": events,
                "answer_text": refusal_text,
                "status": "refused",
                "error_code": outcome.error_code,
                "error_message": outcome.error_message,
            }

        return {
            "working_memory": outcome.working_memory.to_state_dict(),
            "events": events,
        }

    def _route_after_outline_ground(state: AgentGraphState) -> str:
        if state.get("status") == "refused":
            return END
        return "outline_generate"

    async def _outline_generate(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        question = state["question"]
        user_context = UserContext.model_validate(state["user_context"])
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        events: list[dict[str, Any]] = list(state.get("events") or [])
        feedback = str(state.get("outline_feedback") or "")
        previous_outline = state.get("outline")
        skill_catalog = await _fetch_skill_catalog(user_context)

        prompt_tokens = int(state.get("prompt_tokens", 0))
        completion_tokens = int(state.get("completion_tokens", 0))
        total_tokens = int(state.get("total_tokens", 0))

        outline_messages = _build_outline_prompt_messages(
            question,
            working_memory,
            skill_catalog=skill_catalog,
            previous_outline=previous_outline,
            feedback=feedback,
        )
        raw_content = ""
        try:
            response = await deps.llm_router.chat(
                ModelRole.FAST,
                outline_messages,
                response_format={"type": "json_object"},
                temperature=0.0,
            )
            raw_content = response.content
            prompt_tokens += response.prompt_tokens
            completion_tokens += response.completion_tokens
            total_tokens += response.total_tokens or (
                response.prompt_tokens + response.completion_tokens
            )
        except (
            RecoverableToolError,
            RetryableTransientError,
            TimeoutError,
            ConnectionError,
            OSError,
        ):
            raw_content = ""

        outline = _parse_outline_response(
            raw_content,
            question=question,
            working_memory=working_memory,
            feedback=feedback,
        )
        outline_dict = outline.model_dump(mode="json")

        if state.get("auto_approve_outline", False):
            updated_messages = _append_approved_outline_exchange(
                list(state.get("messages") or []),
                outline_dict,
            )
            return {
                "outline": outline_dict,
                "outline_approved": True,
                "pending_interrupt": None,
                "messages": updated_messages,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "events": events,
                "status": "ok",
            }

        interrupt_payload: dict[str, Any] = {
            "kind": "outline_approval",
            "outline": outline_dict,
        }
        _emit_event(
            events,
            event_type=AgentEventType.OUTLINE_INTERRUPT,
            trace_id=trace_id,
            session_id=session_id,
            step=0,
            payload=interrupt_payload,
        )
        return {
            "outline": outline_dict,
            "outline_approved": False,
            "pending_interrupt": interrupt_payload,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "events": events,
            "status": "interrupted",
        }

    def _route_after_outline_generate(state: AgentGraphState) -> str:
        if state.get("outline_approved", False):
            return "react_model"
        return "outline_approval"

    async def _outline_approval(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        events: list[dict[str, Any]] = list(state.get("events") or [])
        payload = state.get("pending_interrupt") or {
            "kind": "outline_approval",
            "outline": state.get("outline"),
        }
        raw_decision = interrupt(payload)
        decision = (
            raw_decision
            if isinstance(raw_decision, OutlineDecision)
            else OutlineDecision.model_validate(raw_decision)
        )

        if decision.action == "approve":
            updated_messages = _append_approved_outline_exchange(
                list(state.get("messages") or []),
                state.get("outline"),
            )
            return {
                "outline_approved": True,
                "pending_interrupt": None,
                "messages": updated_messages,
                "status": "ok",
            }

        if decision.action == "cancel":
            cancel_text = "已根据您的确认取消本次深度分析。"
            messages = [
                *list(state.get("messages") or []),
                {"role": "assistant", "content": cancel_text},
            ]
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=int(state.get("step_count", 0)),
                payload={
                    "status": "cancelled",
                    "answer_text": cancel_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": None,
                    "charts_count": len(state.get("charts") or ()),
                },
            )
            return {
                "outline_approved": False,
                "pending_interrupt": None,
                "messages": messages,
                "events": events,
                "answer_text": cancel_text,
                "status": "cancelled",
            }

        # decision.action == "revise"
        current_revisions = int(state.get("outline_revision_count", 0))
        if current_revisions >= max_outline_revisions:
            brake_msg = (
                f"{BRAKE_MAX_OUTLINE_REVISIONS}: Outline revision count ({current_revisions + 1}) "
                f"exceeded limit ({max_outline_revisions})."
            )
            refusal_text = (
                f"分析大纲修订次数已达到上限（{max_outline_revisions} 次），本次分析已终止。"
                "请整理完整分析需求后重新发起提问。"
            )
            messages = [
                *list(state.get("messages") or []),
                {"role": "assistant", "content": refusal_text},
            ]
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=0,
                payload={
                    "status": "refused",
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": BRAKE_MAX_OUTLINE_REVISIONS,
                    "charts_count": 0,
                },
            )
            return {
                "outline_approved": False,
                "pending_interrupt": None,
                "brake_reason": brake_msg,
                "messages": messages,
                "events": events,
                "answer_text": refusal_text,
                "status": "refused",
                "error_code": BRAKE_MAX_OUTLINE_REVISIONS,
                "error_message": brake_msg,
            }

        return {
            "outline_approved": False,
            "outline_revision_count": current_revisions + 1,
            "outline_feedback": decision.feedback,
            "pending_interrupt": None,
            "status": "ok",
        }

    def _route_after_outline_approval(state: AgentGraphState) -> str:
        status = state.get("status")
        if status in ("cancelled", "refused"):
            return END
        if state.get("outline_approved", False):
            return "react_model"
        return "outline_generate"

    def _build_grounded_or_refusal_brake_exit(
        *,
        brake_code: str,
        brake_reason_text: str,
        working_memory: ProtectedWorkingMemory,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        trace_id: str,
        session_id: str,
        step: int,
        extra_state: AgentGraphState,
        force_refusal: bool = False,
        last_error_code: str | None = None,
        last_error_message: str | None = None,
    ) -> AgentGraphState:
        active_objects = working_memory.active_data_objects()
        if not force_refusal and active_objects:
            fallback_draft = deps.data_executor.format_grounded_fallback_summary(active_objects)
            patch: AgentGraphState = {
                **extra_state,
                "messages": messages,
                "working_memory": working_memory.to_state_dict(),
                "events": events,
                "draft_answer": fallback_draft,
                "brake_reason": f"{brake_code}: {brake_reason_text}",
                "status": "ok",
            }
            return patch
        refusal_text = _format_brake_refusal(
            brake_code,
            brake_reason_text,
            last_error_code=last_error_code,
            last_error_message=last_error_message,
        )
        updated_messages = [*messages, {"role": "assistant", "content": refusal_text}]
        _emit_event(
            events,
            event_type=AgentEventType.FINAL_REPORT,
            trace_id=trace_id,
            session_id=session_id,
            step=step,
            payload={
                "status": "refused",
                "answer_text": refusal_text,
                "grounding_passed": False,
                "judge_status": "skipped",
                "risk_banner": None,
                "error_code": brake_code,
                "charts_count": len(extra_state.get("charts") or ()),
            },
        )
        refusal_patch: AgentGraphState = {
            **extra_state,
            "messages": updated_messages,
            "working_memory": working_memory.to_state_dict(),
            "events": events,
            "answer_text": refusal_text,
            "grounding_passed": False,
            "judge_status": "skipped",
            "brake_reason": f"{brake_code}: {brake_reason_text}",
            "status": "refused",
            "error_code": brake_code,
            "error_message": brake_reason_text,
        }
        return refusal_patch

    async def _react_model(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        policy = DEEP_POLICY if state.get("resolved_mode") == "deep" else FAST_POLICY
        user_context = UserContext.model_validate(state["user_context"])
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        events: list[dict[str, Any]] = list(state.get("events") or [])
        max_context_tokens = int(state.get("max_context_tokens") or deps.max_context_tokens)

        # 1. Step hard brake before invoking Reasoning LLM.
        step_brake = evaluate_step_brake(policy, step_count=int(state.get("step_count", 0)))
        current_step = int(step_brake.state_patch["step_count"])
        if step_brake.tripped:
            clean_msgs = reconcile_dangling_tool_calls(state.get("messages") or ())
            return _build_grounded_or_refusal_brake_exit(
                brake_code=step_brake.code or "MAX_STEPS_EXCEEDED",
                brake_reason_text=step_brake.reason or "Step limit exceeded.",
                working_memory=working_memory,
                messages=clean_msgs,
                events=events,
                trace_id=trace_id,
                session_id=session_id,
                step=current_step,
                extra_state={"step_count": current_step, "charts": list(state.get("charts") or [])},
            )

        # 2. Dangling tool-call reconciliation before building prompt.
        clean_messages = reconcile_dangling_tool_calls(state.get("messages") or ())

        # 3. 3-segment KV-cache-friendly prompt + 60% 3-tier context compaction.
        skill_catalog = await _fetch_skill_catalog(user_context)
        rolling_summary = str(state.get("rolling_summary") or "")
        compaction_count = int(state.get("compaction_count", 0))
        last_compaction_tier = state.get("last_compaction_tier")
        prompt_tokens = int(state.get("prompt_tokens", 0))
        completion_tokens = int(state.get("completion_tokens", 0))
        total_tokens = int(state.get("total_tokens", 0))
        raw_loaded_skills = dict(state.get("loaded_skills") or {})
        loaded_skills = (
            {
                key: skill
                for key, skill in raw_loaded_skills.items()
                if str(skill.get("kind") or "").strip().lower() != SkillKind.ANALYSIS.value
            }
            if policy.mode == "fast"
            else raw_loaded_skills
        )

        composed = composer.compose(
            policy,
            working_memory,
            clean_messages,
            active_tools=ALL_ATOMIC_TOOLS,
            skill_catalog=skill_catalog,
            loaded_skills=loaded_skills,
            rolling_summary=rolling_summary,
        )
        compaction = await compactor.compact(
            protected_messages=composed.protected_messages,
            history_messages=clean_messages,
            max_context_tokens=max_context_tokens,
            rolling_summary=rolling_summary,
            llm_router=deps.llm_router,
        )
        if compaction.compacted:
            clean_messages = list(compaction.history_messages)
            rolling_summary = compaction.rolling_summary
            compaction_count += 1
            last_compaction_tier = compaction.tier
            prompt_tokens += compaction.prompt_tokens_used
            completion_tokens += compaction.completion_tokens_used
            total_tokens += compaction.prompt_tokens_used + compaction.completion_tokens_used
            composed = composer.compose(
                policy,
                working_memory,
                clean_messages,
                active_tools=ALL_ATOMIC_TOOLS,
                skill_catalog=skill_catalog,
                loaded_skills=loaded_skills,
                rolling_summary=rolling_summary,
            )
            _emit_event(
                events,
                event_type=AgentEventType.COMPACTION_APPLIED,
                trace_id=trace_id,
                session_id=session_id,
                step=current_step,
                payload={
                    "tier": compaction.tier,
                    "masked_message_count": compaction.masked_message_count,
                    "summarized_message_count": compaction.summarized_message_count,
                    "utilization_before": compaction.budget_before.utilization_ratio,
                    "utilization_after": compaction.budget_after.utilization_ratio,
                    "protected_tokens": compaction.budget_after.protected_tokens,
                    "history_tokens_before": compaction.budget_before.history_tokens,
                    "history_tokens_after": compaction.budget_after.history_tokens,
                },
            )

        # 4. Emit STEP_STARTED and call Reasoning model with active atomic tool schemas.
        _emit_event(
            events,
            event_type=AgentEventType.STEP_STARTED,
            trace_id=trace_id,
            session_id=session_id,
            step=current_step,
            payload={
                "step": current_step,
                "max_steps": policy.max_steps,
                "mode": policy.mode,
            },
        )
        tool_schemas = build_openai_tool_schemas(ALL_ATOMIC_TOOLS)
        try:
            completion = await deps.llm_router.chat(
                ModelRole.REASONING,
                composed.all_messages,
                tools=tool_schemas,
            )
        except DataPilotError as exc:
            _emit_event(
                events,
                event_type=AgentEventType.ERROR,
                trace_id=trace_id,
                session_id=session_id,
                step=current_step,
                payload={"error_code": exc.code, "message": exc.message},
            )
            status_val: Any = "refused" if isinstance(exc, FailClosedError) else "error"
            return {
                "step_count": current_step,
                "messages": clean_messages,
                "rolling_summary": rolling_summary,
                "compaction_count": compaction_count,
                "last_compaction_tier": last_compaction_tier,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "events": events,
                "answer_text": f"模型调用失败（{exc.code}）：{exc.message}",
                "status": status_val,
                "error_code": exc.code,
                "error_message": exc.message,
            }

        prompt_tokens += completion.prompt_tokens
        completion_tokens += completion.completion_tokens
        total_tokens += completion.total_tokens or (
            completion.prompt_tokens + completion.completion_tokens
        )

        if completion.tool_calls:
            serialized_calls = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": tc.arguments_json,
                    },
                }
                for tc in completion.tool_calls
            ]
            clean_messages.append(
                {
                    "role": "assistant",
                    "content": completion.content or "",
                    "tool_calls": serialized_calls,
                }
            )
            return {
                "step_count": current_step,
                "messages": clean_messages,
                "rolling_summary": rolling_summary,
                "compaction_count": compaction_count,
                "last_compaction_tier": last_compaction_tier,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "events": events,
                "draft_answer": "",
                "status": "ok",
            }

        return {
            "step_count": current_step,
            "messages": clean_messages,
            "rolling_summary": rolling_summary,
            "compaction_count": compaction_count,
            "last_compaction_tier": last_compaction_tier,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "events": events,
            "draft_answer": completion.content,
            "status": "ok",
        }

    def _route_after_react_model(state: AgentGraphState) -> str:
        status = state.get("status")
        if status in ("refused", "error", "cancelled"):
            return END
        if state.get("brake_reason"):
            return "verify_and_finalize"
        if _extract_pending_tool_calls(state.get("messages") or ()):
            return "react_tools"
        return "verify_and_finalize"

    async def _react_tools(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        policy = DEEP_POLICY if state.get("resolved_mode") == "deep" else FAST_POLICY
        user_context = UserContext.model_validate(state["user_context"])
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        ref_time = _parse_reference_time(state.get("reference_time"))
        current_step = int(state.get("step_count", 0))

        messages = list(state.get("messages") or [])
        events = list(state.get("events") or [])
        charts = list(state.get("charts") or [])
        sql_logs = list(state.get("sql_logs") or [])
        proposed_preferences = list(state.get("proposed_preferences") or [])
        raw_loaded_skills = dict(state.get("loaded_skills") or {})
        loaded_skills = (
            {
                key: skill
                for key, skill in raw_loaded_skills.items()
                if str(skill.get("kind") or "").strip().lower() != SkillKind.ANALYSIS.value
            }
            if policy.mode == "fast"
            else raw_loaded_skills
        )

        sql_retry_count = int(state.get("sql_retry_count", 0))
        consecutive_invalid_args = int(state.get("consecutive_invalid_args", 0))
        tool_error_count = int(state.get("tool_error_count", 0))
        call_signature_counts = dict(state.get("call_signature_counts") or {})
        last_call_signature = state.get("last_call_signature")
        consecutive_repeat_count = int(state.get("consecutive_repeat_count", 0))

        pending_calls = _extract_pending_tool_calls(messages)
        for call_id, tool_name, arguments_json in pending_calls:
            # 1. Identical / consecutive repeat call brake BEFORE execution.
            call_brake = evaluate_tool_call_brake(
                policy,
                tool_name=tool_name or "unknown",
                arguments=arguments_json,
                call_signature_counts=call_signature_counts,
                last_call_signature=last_call_signature,
                consecutive_repeat_count=consecutive_repeat_count,
            )
            call_signature_counts = call_brake.state_patch["call_signature_counts"]
            last_call_signature = call_brake.state_patch["last_call_signature"]
            consecutive_repeat_count = call_brake.state_patch["consecutive_repeat_count"]
            if call_brake.tripped:
                reconciled = reconcile_dangling_tool_calls(messages)
                return _build_grounded_or_refusal_brake_exit(
                    brake_code=call_brake.code or "MAX_IDENTICAL_CALLS_EXCEEDED",
                    brake_reason_text=call_brake.reason or "Repeated tool call cap exceeded.",
                    working_memory=working_memory,
                    messages=reconciled,
                    events=events,
                    trace_id=trace_id,
                    session_id=session_id,
                    step=current_step,
                    extra_state={
                        "charts": charts,
                        "sql_logs": sql_logs,
                        "proposed_preferences": proposed_preferences,
                        "loaded_skills": loaded_skills,
                        "sql_retry_count": sql_retry_count,
                        "consecutive_invalid_args": consecutive_invalid_args,
                        "tool_error_count": tool_error_count,
                        "call_signature_counts": call_signature_counts,
                        "last_call_signature": last_call_signature,
                        "consecutive_repeat_count": consecutive_repeat_count,
                    },
                )

            # 2. Execute atomic tool via AgentToolExecutor.
            outcome = await executor.execute_tool(
                tool_name=tool_name,
                arguments=arguments_json,
                user_context=user_context,
                policy=policy,
                session_id=session_id,
                trace_id=trace_id,
                step_index=current_step,
                working_memory=working_memory,
                now=ref_time,
            )
            working_memory = outcome.working_memory

            _emit_event(
                events,
                event_type=AgentEventType.TOOL_CALLED,
                trace_id=trace_id,
                session_id=session_id,
                step=current_step,
                payload={
                    "tool_name": outcome.tool_name,
                    "tool_call_id": call_id,
                    "ok": outcome.ok,
                    "error_kind": outcome.error_kind,
                    "error_code": outcome.error_code,
                    "invalidated_obj_ids": list(outcome.invalidated_obj_ids),
                },
            )
            if outcome.sql_event is not None:
                sql_dict = outcome.sql_event.model_dump(mode="json")
                sql_logs.append(sql_dict)
                _emit_event(
                    events,
                    event_type=AgentEventType.SQL_EXECUTED,
                    trace_id=trace_id,
                    session_id=session_id,
                    step=current_step,
                    payload=sql_dict,
                )
            if outcome.chart_block is not None:
                chart_dict = outcome.chart_block.model_dump(mode="json")
                charts.append(chart_dict)
                _emit_event(
                    events,
                    event_type=AgentEventType.CHART_BLOCK,
                    trace_id=trace_id,
                    session_id=session_id,
                    step=current_step,
                    payload=chart_dict,
                )
            if outcome.loaded_skill is not None:
                loaded_skills[outcome.loaded_skill.skill_key] = outcome.loaded_skill.model_dump(
                    mode="json"
                )
            if outcome.proposed_preference_id is not None:
                proposed_preferences.append(outcome.proposed_preference_id)

            # 3. Human-in-the-loop ask_user pause (handled in dedicated interrupt node).
            if outcome.interrupt_payload is not None:
                _emit_event(
                    events,
                    event_type=AgentEventType.ASK_USER_INTERRUPT,
                    trace_id=trace_id,
                    session_id=session_id,
                    step=current_step,
                    payload=outcome.interrupt_payload,
                )
                return {
                    "messages": messages,
                    "working_memory": working_memory.to_state_dict(),
                    "loaded_skills": loaded_skills,
                    "charts": charts,
                    "sql_logs": sql_logs,
                    "proposed_preferences": proposed_preferences,
                    "events": events,
                    "sql_retry_count": sql_retry_count,
                    "consecutive_invalid_args": consecutive_invalid_args,
                    "tool_error_count": tool_error_count,
                    "call_signature_counts": call_signature_counts,
                    "last_call_signature": last_call_signature,
                    "consecutive_repeat_count": consecutive_repeat_count,
                    "pending_interrupt": outcome.interrupt_payload,
                    "status": "interrupted",
                }

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": outcome.tool_name,
                    "content": outcome.content,
                }
            )

            # 4. Immediate Fail-Closed stop with zero retries.
            if outcome.error_kind == "fail_closed":
                reconciled = reconcile_dangling_tool_calls(messages)
                refusal_text = _format_fail_closed_refusal(
                    outcome.error_code, outcome.error_message
                )
                reconciled.append({"role": "assistant", "content": refusal_text})
                _emit_event(
                    events,
                    event_type=AgentEventType.FINAL_REPORT,
                    trace_id=trace_id,
                    session_id=session_id,
                    step=current_step,
                    payload={
                        "status": "refused",
                        "answer_text": refusal_text,
                        "grounding_passed": False,
                        "judge_status": "skipped",
                        "risk_banner": None,
                        "error_code": outcome.error_code,
                        "charts_count": len(charts),
                    },
                )
                return {
                    "messages": reconciled,
                    "working_memory": working_memory.to_state_dict(),
                    "loaded_skills": loaded_skills,
                    "charts": charts,
                    "sql_logs": sql_logs,
                    "proposed_preferences": proposed_preferences,
                    "events": events,
                    "sql_retry_count": sql_retry_count,
                    "consecutive_invalid_args": consecutive_invalid_args,
                    "tool_error_count": tool_error_count,
                    "call_signature_counts": call_signature_counts,
                    "last_call_signature": last_call_signature,
                    "consecutive_repeat_count": consecutive_repeat_count,
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "status": "refused",
                    "error_code": outcome.error_code,
                    "error_message": outcome.error_message,
                }

            # 5. Update recoverable / invalid_args brakes (SQL retry checked first on SQL errors).
            if outcome.error_kind in ("invalid_args", "recoverable"):
                sql_brake_tripped = None
                if outcome.tool_name == "run_warehouse_sql" and outcome.error_kind == "recoverable":
                    sql_brake = evaluate_sql_retry_brake(
                        policy, sql_retry_count=sql_retry_count, succeeded=False
                    )
                    sql_retry_count = int(sql_brake.state_patch["sql_retry_count"])
                    if sql_brake.tripped:
                        sql_brake_tripped = sql_brake

                err_brake = evaluate_tool_error_brake(
                    policy,
                    tool_error_count=tool_error_count,
                    consecutive_invalid_args=consecutive_invalid_args,
                    is_invalid_args=(outcome.error_kind == "invalid_args"),
                    had_error=True,
                )
                tool_error_count = int(err_brake.state_patch["tool_error_count"])
                consecutive_invalid_args = int(err_brake.state_patch["consecutive_invalid_args"])

                tripped_brake = sql_brake_tripped or (err_brake if err_brake.tripped else None)
                if tripped_brake is not None:
                    reconciled = reconcile_dangling_tool_calls(messages)
                    return _build_grounded_or_refusal_brake_exit(
                        brake_code=tripped_brake.code or "MAX_TOOL_ERRORS_EXCEEDED",
                        brake_reason_text=tripped_brake.reason or "Tool error brake exceeded.",
                        working_memory=working_memory,
                        messages=reconciled,
                        events=events,
                        trace_id=trace_id,
                        session_id=session_id,
                        step=current_step,
                        force_refusal=True,
                        last_error_code=outcome.error_code,
                        last_error_message=outcome.error_message,
                        extra_state={
                            "charts": charts,
                            "sql_logs": sql_logs,
                            "proposed_preferences": proposed_preferences,
                            "loaded_skills": loaded_skills,
                            "sql_retry_count": sql_retry_count,
                            "consecutive_invalid_args": consecutive_invalid_args,
                            "tool_error_count": tool_error_count,
                            "call_signature_counts": call_signature_counts,
                            "last_call_signature": last_call_signature,
                            "consecutive_repeat_count": consecutive_repeat_count,
                        },
                    )
            else:
                reset_err = evaluate_tool_error_brake(
                    policy,
                    tool_error_count=tool_error_count,
                    consecutive_invalid_args=consecutive_invalid_args,
                    had_error=False,
                )
                consecutive_invalid_args = int(reset_err.state_patch["consecutive_invalid_args"])
                if outcome.tool_name == "run_warehouse_sql":
                    reset_sql = evaluate_sql_retry_brake(
                        policy, sql_retry_count=sql_retry_count, succeeded=True
                    )
                    sql_retry_count = int(reset_sql.state_patch["sql_retry_count"])

        return {
            "messages": messages,
            "working_memory": working_memory.to_state_dict(),
            "loaded_skills": loaded_skills,
            "charts": charts,
            "sql_logs": sql_logs,
            "proposed_preferences": proposed_preferences,
            "events": events,
            "sql_retry_count": sql_retry_count,
            "consecutive_invalid_args": consecutive_invalid_args,
            "tool_error_count": tool_error_count,
            "call_signature_counts": call_signature_counts,
            "last_call_signature": last_call_signature,
            "consecutive_repeat_count": consecutive_repeat_count,
            "status": "ok",
        }

    def _route_after_react_tools(state: AgentGraphState) -> str:
        status = state.get("status")
        if status == "interrupted" and state.get("pending_interrupt") is not None:
            return "ask_user_wait"
        if status in ("refused", "error", "cancelled"):
            return END
        if state.get("brake_reason"):
            return "verify_and_finalize"
        return "react_model"

    async def _ask_user_wait(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        events = list(state.get("events") or [])
        payload = state.get("pending_interrupt") or {"kind": "ask_user"}
        raw_decision = interrupt(payload)
        decision = (
            raw_decision
            if isinstance(raw_decision, AskUserDecision)
            else AskUserDecision.model_validate(raw_decision)
        )
        messages = list(state.get("messages") or [])
        if decision.cancelled:
            cancel_text = "已取消本次澄清与分析。"
            reconciled = reconcile_dangling_tool_calls(messages)
            reconciled.append({"role": "assistant", "content": cancel_text})
            _emit_event(
                events,
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=trace_id,
                session_id=session_id,
                step=int(state.get("step_count", 0)),
                payload={
                    "status": "cancelled",
                    "answer_text": cancel_text,
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "error_code": None,
                    "charts_count": len(state.get("charts") or ()),
                },
            )
            return {
                "messages": reconciled,
                "events": events,
                "pending_interrupt": None,
                "answer_text": cancel_text,
                "status": "cancelled",
            }

        pending_calls = _extract_pending_tool_calls(messages)
        ask_call_id = next(
            (call_id for call_id, name, _ in pending_calls if name == "ask_user"),
            pending_calls[0][0] if pending_calls else "ask_user_call",
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": ask_call_id,
                "name": "ask_user",
                "content": json.dumps(
                    {"status": "answered", "answer": decision.answer},
                    ensure_ascii=False,
                ),
            }
        )
        return {
            "messages": messages,
            "pending_interrupt": None,
            "status": "ok",
        }

    def _route_after_ask_user_wait(state: AgentGraphState) -> str:
        if state.get("status") == "cancelled":
            return END
        if _extract_pending_tool_calls(state.get("messages") or ()):
            return "react_tools"
        return "react_model"

    async def _verify_and_finalize(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        question = state["question"]
        policy = DEEP_POLICY if state.get("resolved_mode") == "deep" else FAST_POLICY
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        events = list(state.get("events") or [])
        messages = list(state.get("messages") or [])
        current_step = int(state.get("step_count", 0))

        draft_answer = str(state.get("draft_answer") or "")
        active_objects = working_memory.active_data_objects()
        if not draft_answer.strip() and active_objects:
            draft_answer = deps.data_executor.format_grounded_fallback_summary(active_objects)

        object_previews = _collect_object_previews(deps, working_memory)
        outcome = await verifier.verify_and_refine(
            question=question,
            draft_answer=draft_answer,
            policy=policy,
            working_memory=working_memory,
            object_previews=object_previews or None,
        )

        prompt_tokens = int(state.get("prompt_tokens", 0)) + outcome.prompt_tokens
        completion_tokens = int(state.get("completion_tokens", 0)) + outcome.completion_tokens
        total_tokens = (
            int(state.get("total_tokens", 0)) + outcome.prompt_tokens + outcome.completion_tokens
        )

        _emit_event(
            events,
            event_type=AgentEventType.VERIFICATION_STATUS,
            trace_id=trace_id,
            session_id=session_id,
            step=current_step,
            payload={
                "grounding_passed": outcome.grounding_passed,
                "grounding_rewrite_count": outcome.grounding_rewrite_count,
                "used_deterministic_fallback": outcome.used_deterministic_fallback,
                "ungrounded_numbers": list(outcome.ungrounded_numbers),
                "judge_status": outcome.judge_status,
                "judge_findings": [f.model_dump(mode="json") for f in outcome.judge_findings],
                "judge_revision_count": outcome.judge_revision_count,
                "has_risk_banner": outcome.risk_banner is not None,
            },
        )

        # Contract: outcome.final_text already includes outcome.risk_banner when applicable.
        final_text = outcome.final_text
        messages.append({"role": "assistant", "content": final_text})

        _emit_event(
            events,
            event_type=AgentEventType.FINAL_REPORT,
            trace_id=trace_id,
            session_id=session_id,
            step=current_step,
            payload={
                "status": "ok",
                "answer_text": final_text,
                "grounding_passed": outcome.grounding_passed,
                "judge_status": outcome.judge_status,
                "risk_banner": outcome.risk_banner,
                "error_code": None,
                "charts_count": len(state.get("charts") or ()),
            },
        )

        return {
            "messages": messages,
            "events": events,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "answer_text": final_text,
            "grounding_passed": outcome.grounding_passed,
            "grounding_rewrite_count": outcome.grounding_rewrite_count,
            "judge_status": outcome.judge_status,
            "judge_findings": [finding.description for finding in outcome.judge_findings],
            "judge_revision_count": outcome.judge_revision_count,
            "risk_banner": outcome.risk_banner,
            "status": "ok",
            "error_code": None,
            "error_message": None,
        }

    builder: StateGraph[AgentGraphState, Any, Any, Any] = StateGraph(AgentGraphState)
    builder.add_node("prepare_turn", _prepare_turn)
    builder.add_node("outline_ground", _outline_ground)
    builder.add_node("outline_generate", _outline_generate)
    builder.add_node("outline_approval", _outline_approval)
    builder.add_node("react_model", _react_model)
    builder.add_node("react_tools", _react_tools)
    builder.add_node("ask_user_wait", _ask_user_wait)
    builder.add_node("verify_and_finalize", _verify_and_finalize)

    builder.add_edge(START, "prepare_turn")
    builder.add_conditional_edges(
        "prepare_turn",
        _route_after_prepare,
        {END: END, "outline_ground": "outline_ground", "react_model": "react_model"},
    )
    builder.add_conditional_edges(
        "outline_ground",
        _route_after_outline_ground,
        {END: END, "outline_generate": "outline_generate"},
    )
    builder.add_conditional_edges(
        "outline_generate",
        _route_after_outline_generate,
        {"react_model": "react_model", "outline_approval": "outline_approval"},
    )
    builder.add_conditional_edges(
        "outline_approval",
        _route_after_outline_approval,
        {END: END, "react_model": "react_model", "outline_generate": "outline_generate"},
    )
    builder.add_conditional_edges(
        "react_model",
        _route_after_react_model,
        {END: END, "react_tools": "react_tools", "verify_and_finalize": "verify_and_finalize"},
    )
    builder.add_conditional_edges(
        "react_tools",
        _route_after_react_tools,
        {
            END: END,
            "ask_user_wait": "ask_user_wait",
            "react_model": "react_model",
            "verify_and_finalize": "verify_and_finalize",
        },
    )
    builder.add_conditional_edges(
        "ask_user_wait",
        _route_after_ask_user_wait,
        {END: END, "react_tools": "react_tools", "react_model": "react_model"},
    )
    builder.add_edge("verify_and_finalize", END)

    return builder.compile(checkpointer=saver)


__all__ = [
    "BRAKE_MAX_OUTLINE_REVISIONS",
    "DEFAULT_MAX_OUTLINE_REVISIONS",
    "EventEmitter",
    "ModeClassifier",
    "_ACTIVE_EVENT_EMITTER",
    "build_agent_graph",
    "resolve_mode",
]
