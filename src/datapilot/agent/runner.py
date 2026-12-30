"""Business-agnostic async Agent orchestration loop, reconciliation, and memory SessionStore."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from datapilot.agent.budget import (
    current_prompt_tokens,
    effective_context_limit,
    prune_old_tool_outputs,
    truncate_tool_payload,
)
from datapilot.agent.grounding import (
    GroundingSeverity,
    MaterializedDataObject,
    render_deterministic_fallback,
    render_soft_grounding_appendix,
    verify_answer_numbers,
)
from datapilot.agent.policy import (
    BrakeDecision,
    BrakeReason,
    FastPolicy,
    LoopCounters,
    canonical_tool_signature,
    check_hard_brakes,
)
from datapilot.agent.prompts import build_system_prompt
from datapilot.agent.tools import (
    TOOL_DEFINITIONS,
    AgentPorts,
    AgentToolExecutor,
    ToolArgumentError,
)
from datapilot.core.contracts import (
    AgentEvent,
    ChatMessage,
    ChatToolCall,
    DataObjectMeta,
    SessionState,
    SessionStore,
)
from datapilot.data.guardrails.models import GuardrailContext
from datapilot.llm.chat import ModelRouter
from datapilot.semantic.retriever import AccessScope

DEFAULT_TIMEZONE = ZoneInfo("Asia/Shanghai")
INTERRUPTED_TOOL_PAYLOAD = json.dumps(
    {
        "status": "interrupted",
        "message": "上次执行因服务中断未完成，未产出数据，请按需重试",
    },
    ensure_ascii=False,
)

__all__ = [
    "AgentRunResult",
    "AgentRunner",
    "DEFAULT_TIMEZONE",
    "INTERRUPTED_TOOL_PAYLOAD",
    "InMemorySessionStore",
    "reconcile_dangling_tool_calls",
]


def reconcile_dangling_tool_calls(messages: Sequence[ChatMessage]) -> list[ChatMessage]:
    """Ensure every historical assistant tool_call_id has a matching role='tool' receipt.

    Missing receipts receive a synthetic status='interrupted' tool message right after any
    existing sibling tool results, preserving completed sibling outcomes and preventing HTTP 400.
    """
    reconciled: list[ChatMessage] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        reconciled.append(msg)
        idx += 1
        if msg.role != "assistant" or not msg.tool_calls:
            continue

        received_ids: set[str] = set()
        while idx < total and messages[idx].role == "tool":
            tool_msg = messages[idx]
            reconciled.append(tool_msg)
            if tool_msg.tool_call_id:
                received_ids.add(tool_msg.tool_call_id)
            idx += 1

        for tc in msg.tool_calls:
            if tc.id not in received_ids:
                reconciled.append(
                    ChatMessage(
                        role="tool",
                        content=INTERRUPTED_TOOL_PAYLOAD,
                        tool_call_id=tc.id,
                        name=tc.name,
                    )
                )
    return reconciled


class InMemorySessionStore:
    """Minimal in-memory SessionStore for Spec A single-turn and test execution."""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    async def load(self, session_id: str) -> SessionState | None:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        return SessionState(
            session_id=state.session_id,
            messages=list(state.messages),
            data_objects=list(state.data_objects),
            status=state.status,
            pending_tool_call_id=state.pending_tool_call_id,
        )

    async def save(self, state: SessionState) -> None:
        self._sessions[state.session_id] = SessionState(
            session_id=state.session_id,
            messages=list(state.messages),
            data_objects=list(state.data_objects),
            status=state.status,
            pending_tool_call_id=state.pending_tool_call_id,
        )


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    """Structured end-to-end outcome of one AgentRunner turn."""

    answer: str
    session_id: str
    events: tuple[AgentEvent, ...]
    data_objects: tuple[DataObjectMeta, ...]
    materialized_objects: tuple[MaterializedDataObject, ...]
    grounding_passed: bool
    grounding_retries: int
    grounding_fallback_used: bool
    grounding_ungrounded_numbers: tuple[str, ...]
    brake_triggered: BrakeReason | None
    steps: int
    sql_attempts: int
    sql_first_pass_ok: bool | None
    sql_self_healed: bool
    executed_sqls: tuple[dict[str, Any], ...]
    tool_trace: tuple[dict[str, Any], ...]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    grounding_severity: GroundingSeverity = "pass"


def _parse_tool_arguments(raw_args: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        raise ToolArgumentError(f"工具参数不是合法 JSON: {exc.msg}") from None
    if not isinstance(parsed, dict):
        raise ToolArgumentError("工具参数 JSON 顶层必须为对象")
    return parsed


def _build_grounding_retry_message(ungrounded: Sequence[str], *, has_data: bool) -> str:
    listed = "、".join(ungrounded[:10])
    if has_data:
        return (
            f"数字溯源核查未通过：以下数字无法从本轮实查结果表溯源 -> {listed}。\n"
            "请严格只引用本轮查询结果中的精确数值（切勿对 ROI/CTR/CVR/LTV/留存率等不可加比率"
            "做求和或求平均，也勿编造未查出的数值），重新输出最终回答；"
            "如需额外汇总请改用 `run_warehouse_sql` 计算。"
        )
    return (
        f"数字溯源核查未通过：本轮尚未成功执行数仓查询，以下业务数字缺乏数据依据 -> {listed}。\n"
        "请先通过检索与 `run_warehouse_sql` 查询真实数据后再回答；"
        "若因权限或口径限制无法查询，请诚实说明原因且不要编造任何业务数字。"
    )


def _compute_sql_attribution(
    executed_sqls: Sequence[dict[str, Any]],
) -> tuple[int, bool | None, bool]:
    attempts = len(executed_sqls)
    if attempts == 0:
        return 0, None, False
    first_ok = executed_sqls[0].get("status") == "ok"
    had_failure = any(item.get("status") != "ok" for item in executed_sqls)
    had_success = any(item.get("status") == "ok" for item in executed_sqls)
    return attempts, first_ok, (had_failure and had_success)


class AgentRunner:
    """Minimal transparent async Agent loop (zero LangGraph, zero direct DB/HTTP coupling)."""

    def __init__(
        self,
        *,
        router: ModelRouter,
        ports: AgentPorts,
        policy: FastPolicy | None = None,
        session_store: SessionStore | None = None,
        max_sql_rows: int = 500,
    ) -> None:
        self._router = router
        self._ports = ports
        self._policy = policy or FastPolicy()
        self._session_store: SessionStore = session_store or InMemorySessionStore()
        self._max_sql_rows = max_sql_rows

    async def run(
        self,
        question: str,
        *,
        access_scope: AccessScope,
        domain_code: str | None = None,
        reference_date: date | None = None,
        session_id: str | None = None,
    ) -> AgentRunResult:
        """Execute one Fast Path question-answering turn end to end."""
        cleaned_question = question.strip()
        if not cleaned_question:
            raise ValueError("提问内容不能为空")

        ref_date = (
            reference_date if reference_date is not None else datetime.now(DEFAULT_TIMEZONE).date()
        )
        reference_now = datetime(
            ref_date.year,
            ref_date.month,
            ref_date.day,
            23,
            59,
            59,
            tzinfo=DEFAULT_TIMEZONE,
        )
        sid = session_id or uuid.uuid4().hex
        state = await self._session_store.load(sid)
        if state is None:
            state = SessionState(session_id=sid)

        if not state.messages:
            available_domains = await self._ports.list_published_domains(access_scope)
            sys_prompt = build_system_prompt(
                reference_date=ref_date,
                available_domains=available_domains,
                tools=TOOL_DEFINITIONS,
                mode=self._policy.mode,
                preferred_domain_code=domain_code,
            )
            state.messages.append(ChatMessage(role="system", content=sys_prompt))

        state.messages = reconcile_dangling_tool_calls(state.messages)
        state.messages.append(ChatMessage(role="user", content=cleaned_question))

        # Session always begins with an EMPTY Gate-1/Gate-2 visibility whitelist (Not-in-View).
        initial_ctx = GuardrailContext(
            access_scope=access_scope,
            domain_code=domain_code,
            reference_now=reference_now,
        )
        tool_executor = AgentToolExecutor(
            ports=self._ports,
            initial_context=initial_ctx,
            preferred_domain_code=domain_code,
            max_sql_rows=self._max_sql_rows,
        )

        counters = LoopCounters()
        events: list[AgentEvent] = []
        tool_trace: list[dict[str, Any]] = []
        fold_summaries: dict[str, str] = {}
        latest_data_obj_tool_call_id: str | None = None
        prior_assistant_steps = sum(1 for m in state.messages if m.role == "assistant")
        last_measured_prompt_tokens: int | None = None
        messages_at_last_measurement = 0
        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_tokens = 0
        active_model = self._router.client_for("reasoning").model_name
        eff_limit = effective_context_limit(self._router.client_for("reasoning").context_window)

        grounding_retries = 0
        grounding_passed = True
        grounding_severity: GroundingSeverity = "pass"
        grounding_fallback_used = False
        ungrounded_numbers: tuple[str, ...] = ()
        brake_triggered: BrakeReason | None = None
        final_answer = ""

        def _handle_invalid_tool_args(tc: ChatToolCall, exc: ToolArgumentError) -> BrakeDecision:
            counters.consecutive_invalid_args += 1
            counters.tool_error_counts[tc.name] = counters.tool_error_counts.get(tc.name, 0) + 1
            err_content = truncate_tool_payload({"status": "error", "error": str(exc)})
            state.messages.append(
                ChatMessage(
                    role="tool",
                    content=err_content,
                    tool_call_id=tc.id,
                    name=tc.name,
                )
            )
            tool_trace.append({"step": counters.steps, "tool": tc.name, "status": "invalid_args"})
            events.append(
                AgentEvent(
                    kind="tool_result",
                    step=counters.steps,
                    tool_name=tc.name,
                    tool_call_id=tc.id,
                    message=f"工具参数无效: {exc}",
                    data={"status": "invalid_args"},
                )
            )
            return check_hard_brakes(counters, self._policy)

        while True:
            state.messages = reconcile_dangling_tool_calls(state.messages)
            brake = check_hard_brakes(counters, self._policy)
            if brake.triggered:
                brake_triggered = brake.reason
                final_answer = render_deterministic_fallback(
                    tool_executor.materialized_objects,
                    reason=brake.message,
                )
                state.messages.append(ChatMessage(role="assistant", content=final_answer))
                break

            est_tokens = current_prompt_tokens(
                state.messages,
                last_measured_prompt_tokens=last_measured_prompt_tokens,
                messages_at_last_measurement=messages_at_last_measurement,
            )
            protected_ids = (
                frozenset({latest_data_obj_tool_call_id})
                if latest_data_obj_tool_call_id is not None
                else frozenset()
            )
            state.messages, did_prune = prune_old_tool_outputs(
                state.messages,
                effective_limit=eff_limit,
                estimated_tokens=est_tokens,
                protected_tool_call_ids=protected_ids,
                fold_summaries=fold_summaries,
            )
            if did_prune:
                last_measured_prompt_tokens = None
                messages_at_last_measurement = 0

            next_step = counters.steps + 1
            events.append(
                AgentEvent(
                    kind="thinking",
                    step=next_step,
                    message=f"第 {next_step} 步：正在规划分析路径",
                )
            )

            resp = await self._router.complete(
                "reasoning",
                state.messages,
                tools=TOOL_DEFINITIONS,
                step_hint=prior_assistant_steps + next_step,
            )
            active_model = resp.model or active_model
            counters.steps += 1
            if resp.usage.prompt_tokens is not None:
                last_measured_prompt_tokens = resp.usage.prompt_tokens
                messages_at_last_measurement = len(state.messages)
                step_in = resp.usage.prompt_tokens
            else:
                step_in = est_tokens
            step_out = resp.usage.completion_tokens or 0
            total_prompt_tokens += step_in
            total_completion_tokens += step_out
            step_total = (
                resp.usage.total_tokens
                if resp.usage.total_tokens is not None
                else (step_in + step_out)
            )
            total_tokens += step_total

            state.messages.append(resp.message)

            if resp.message.tool_calls:
                stop_loop_reason: BrakeReason | None = None
                stop_loop_message = ""

                for tc in resp.message.tool_calls:
                    if stop_loop_reason is not None:
                        state.messages.append(
                            ChatMessage(
                                role="tool",
                                content=INTERRUPTED_TOOL_PAYLOAD,
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        continue

                    try:
                        parsed_args = _parse_tool_arguments(tc.arguments)
                    except ToolArgumentError as exc:
                        mid_brake = _handle_invalid_tool_args(tc, exc)
                        if mid_brake.triggered:
                            stop_loop_reason = mid_brake.reason
                            stop_loop_message = mid_brake.message
                        continue

                    sig = canonical_tool_signature(tc.name, parsed_args)
                    counters.call_signature_counts[sig] = (
                        counters.call_signature_counts.get(sig, 0) + 1
                    )
                    dup_brake = check_hard_brakes(counters, self._policy)
                    if dup_brake.triggered:
                        state.messages.append(
                            ChatMessage(
                                role="tool",
                                content=truncate_tool_payload(
                                    {"status": "blocked", "error": dup_brake.message}
                                ),
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                        tool_trace.append(
                            {"step": counters.steps, "tool": tc.name, "status": "duplicate_blocked"}
                        )
                        stop_loop_reason = dup_brake.reason
                        stop_loop_message = dup_brake.message
                        continue

                    events.append(
                        AgentEvent(
                            kind="tool_start",
                            step=counters.steps,
                            tool_name=tc.name,
                            tool_call_id=tc.id,
                            message=f"正在调用 `{tc.name}`",
                            data={"arguments": parsed_args},
                        )
                    )
                    try:
                        outcome = await tool_executor.execute(tc.name, parsed_args)
                    except ToolArgumentError as exc:
                        mid_brake = _handle_invalid_tool_args(tc, exc)
                        if mid_brake.triggered:
                            stop_loop_reason = mid_brake.reason
                            stop_loop_message = mid_brake.message
                        continue

                    counters.consecutive_invalid_args = 0
                    if outcome.is_error:
                        counters.tool_error_counts[tc.name] = (
                            counters.tool_error_counts.get(tc.name, 0) + 1
                        )
                    if outcome.is_sql_failure:
                        counters.sql_failures += 1
                    elif tc.name == "run_warehouse_sql" and not outcome.is_error:
                        latest_data_obj_tool_call_id = tc.id

                    if outcome.fold_summary:
                        fold_summaries[tc.id] = outcome.fold_summary
                    state.messages.append(
                        ChatMessage(
                            role="tool",
                            content=outcome.content,
                            tool_call_id=tc.id,
                            name=tc.name,
                        )
                    )
                    tool_trace.append(
                        {
                            "step": counters.steps,
                            "tool": tc.name,
                            "arguments": parsed_args,
                            "status": outcome.event_data.get("status", "ok"),
                        }
                    )
                    events.append(
                        AgentEvent(
                            kind="tool_result",
                            step=counters.steps,
                            tool_name=tc.name,
                            tool_call_id=tc.id,
                            message=outcome.event_summary,
                            data=dict(outcome.event_data),
                        )
                    )

                    post_brake = check_hard_brakes(counters, self._policy)
                    if post_brake.triggered:
                        stop_loop_reason = post_brake.reason
                        stop_loop_message = post_brake.message

                if stop_loop_reason is not None:
                    brake_triggered = stop_loop_reason
                    final_answer = render_deterministic_fallback(
                        tool_executor.materialized_objects,
                        reason=stop_loop_message,
                    )
                    state.messages.append(ChatMessage(role="assistant", content=final_answer))
                    break
                continue

            # No tool calls -> candidate final answer -> 0-Token numeric grounding gate.
            candidate_text = (resp.message.content or "").strip()
            if not candidate_text:
                final_answer = render_deterministic_fallback(
                    tool_executor.materialized_objects,
                    reason="模型未返回有效文本内容",
                )
                state.messages[-1] = ChatMessage(role="assistant", content=final_answer)
                break
            check = verify_answer_numbers(
                candidate_text,
                tool_executor.materialized_objects,
                retrieved_constant_texts=tool_executor.retrieved_constant_texts,
            )
            if check.passed:
                grounding_passed = True
                grounding_severity = "pass"
                ungrounded_numbers = ()
                final_answer = candidate_text
                break

            ungrounded_numbers = check.ungrounded_numbers
            if (
                grounding_retries < self._policy.max_grounding_retries
                and counters.steps < self._policy.max_steps
            ):
                grounding_retries += 1
                state.messages.append(
                    ChatMessage(
                        role="user",
                        content=_build_grounding_retry_message(
                            ungrounded_numbers,
                            has_data=bool(tool_executor.materialized_objects),
                        ),
                    )
                )
                continue

            grounding_passed = False
            grounding_severity = check.severity
            if check.severity == "hard_block" or not tool_executor.materialized_objects:
                grounding_fallback_used = True
                final_answer = render_deterministic_fallback(
                    tool_executor.materialized_objects,
                    reason="正文存在高危未溯源或不可加误算数值，已自动切换为确定性实查结果",
                )
            else:
                grounding_fallback_used = False
                final_answer = candidate_text + render_soft_grounding_appendix(
                    tool_executor.materialized_objects,
                    ungrounded_numbers,
                )
            state.messages[-1] = ChatMessage(role="assistant", content=final_answer)
            break

        state.data_objects.extend(tool_executor.data_object_metas)
        state.status = "completed"
        await self._session_store.save(state)

        events.append(
            AgentEvent(
                kind="final",
                step=counters.steps,
                message=final_answer,
                data={
                    "data_objects": [m.obj_id for m in tool_executor.data_object_metas],
                    "grounding_passed": grounding_passed,
                    "grounding_severity": grounding_severity,
                    "grounding_fallback_used": grounding_fallback_used,
                    "brake_triggered": brake_triggered,
                },
            )
        )
        sql_attempts, sql_first_pass_ok, sql_self_healed = _compute_sql_attribution(
            tool_executor.executed_sqls
        )
        return AgentRunResult(
            answer=final_answer,
            session_id=sid,
            events=tuple(events),
            data_objects=tool_executor.data_object_metas,
            materialized_objects=tool_executor.materialized_objects,
            grounding_passed=grounding_passed,
            grounding_retries=grounding_retries,
            grounding_fallback_used=grounding_fallback_used,
            grounding_ungrounded_numbers=ungrounded_numbers,
            brake_triggered=brake_triggered,
            steps=counters.steps,
            sql_attempts=sql_attempts,
            sql_first_pass_ok=sql_first_pass_ok,
            sql_self_healed=sql_self_healed,
            executed_sqls=tool_executor.executed_sqls,
            tool_trace=tuple(tool_trace),
            prompt_tokens=total_prompt_tokens,
            completion_tokens=total_completion_tokens,
            total_tokens=total_tokens,
            model=active_model,
            grounding_severity=grounding_severity,
        )
