"""Minimal 2-node LangGraph StateGraph (model <-> tools) with 3 inline hard brakes."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from opentelemetry import trace
from opentelemetry.trace import Tracer

from datapilot.agent.context import truncate_history_to_budget
from datapilot.agent.judge import GroundingOutcome, verify_and_ground_answer
from datapilot.agent.prompt import PromptComposer
from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentGraphState,
    ProtectedWorkingMemory,
    ToolRuntimeDeps,
)
from datapilot.agent.tools import AgentToolExecutor
from datapilot.core.errors import DataPilotError, FailClosedError
from datapilot.core.policy import DEFAULT_POLICY, HarnessPolicy
from datapilot.core.security import UserContext
from datapilot.llm.config import ModelRole
from datapilot.observability.tracing import (
    ATTR_DATAPILOT_ERROR_CODE,
    ATTR_DATAPILOT_TRACE_ID,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    trace_span,
)

type EventEmitter = Callable[[AgentEvent], None]
type PostAnswerHook = Callable[..., Awaitable[GroundingOutcome]]

BRAKE_MAX_STEPS = "MAX_STEPS_EXCEEDED"
BRAKE_MAX_SQL_RETRIES = "MAX_SQL_RETRIES_EXCEEDED"
BRAKE_MAX_CONSECUTIVE_REPEATS = "MAX_CONSECUTIVE_REPEATS_EXCEEDED"

_SQL_TOOLS = frozenset({"run_warehouse_sql", "run_duckdb_sql"})
_ACTIVE_EVENT_EMITTER: ContextVar[EventEmitter | None] = ContextVar(
    "datapilot_agent_event_emitter",
    default=None,
)


def canonicalize_tool_signature(tool_name: str, arguments: str | Mapping[str, Any]) -> str:
    """Produce a deterministic tool call signature resilient to key order and whitespace."""
    clean_name = tool_name.strip()
    if not clean_name:
        raise ValueError("tool_name must be non-empty.")
    if isinstance(arguments, Mapping):
        canonical_args = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
        )
    else:
        stripped = arguments.strip()
        if not stripped:
            canonical_args = "{}"
        else:
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                canonical_args = f"raw:{' '.join(stripped.split())}"
            else:
                canonical_args = json.dumps(
                    parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                )
    return f"{clean_name}:{canonical_args}"


def _emit_event(
    events_log: list[dict[str, Any]],
    *,
    event_type: AgentEventType,
    trace_id: str,
    session_id: str,
    step: int,
    payload: Mapping[str, Any],
) -> None:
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
    for obj in working_memory.data_objects:
        try:
            previews[obj.obj_id] = deps.data_executor.format_grounded_fallback_summary(
                (obj,), max_rows=10
            )
        except (DataPilotError, OSError, ValueError):
            continue
    return previews


def _brake_exit_patch(
    *,
    brake_code: str,
    brake_reason_text: str,
    working_memory: ProtectedWorkingMemory,
    messages: list[dict[str, Any]],
    events: list[dict[str, Any]],
    extra_state: Mapping[str, Any],
    force_refusal: bool = False,
    last_error_code: str | None = None,
    last_error_message: str | None = None,
) -> AgentGraphState:
    """Return a grounded fallback summary if data exists (unless forced), else refusal."""
    full_reason = f"{brake_code}: {brake_reason_text}"
    if not force_refusal and working_memory.data_objects:
        return {
            **extra_state,  # type: ignore[typeddict-item]
            "messages": messages,
            "working_memory": working_memory.to_state_dict(),
            "events": events,
            "brake_reason": full_reason,
            "status": "ok",
            "error_code": None,
            "error_message": None,
        }
    refusal = _format_brake_refusal(
        brake_code,
        brake_reason_text,
        last_error_code=last_error_code,
        last_error_message=last_error_message,
    )
    return {
        **extra_state,  # type: ignore[typeddict-item]
        "messages": [*messages, {"role": "assistant", "content": refusal}],
        "working_memory": working_memory.to_state_dict(),
        "events": events,
        "answer_text": refusal,
        "grounding_passed": False,
        "brake_reason": full_reason,
        "status": "refused",
        "error_code": brake_code,
        "error_message": brake_reason_text,
    }


def build_agent_graph(
    deps: ToolRuntimeDeps,
    *,
    policy: HarnessPolicy = DEFAULT_POLICY,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    prompt_composer: PromptComposer | None = None,
    tool_executor: AgentToolExecutor | None = None,
    post_answer_hook: PostAnswerHook | None = None,
    tracer: Tracer | None = None,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the 2-node LangGraph StateGraph (model <-> tools) with optional checkpointer."""
    composer = prompt_composer if prompt_composer is not None else PromptComposer()
    executor = tool_executor if tool_executor is not None else AgentToolExecutor(deps)
    hook: PostAnswerHook = (
        post_answer_hook if post_answer_hook is not None else verify_and_ground_answer
    )
    active_tracer: Tracer = tracer if tracer is not None else trace.get_tracer("datapilot.agent")
    active_tools = executor.tool_names()

    def _finish_with_brake(
        *,
        brake_code: str,
        brake_reason_text: str,
        working_memory: ProtectedWorkingMemory,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        extra_state: Mapping[str, Any],
        force_refusal: bool = False,
        last_error_code: str | None = None,
        last_error_message: str | None = None,
    ) -> AgentGraphState:
        patch = _brake_exit_patch(
            brake_code=brake_code,
            brake_reason_text=brake_reason_text,
            working_memory=working_memory,
            messages=messages,
            events=events,
            extra_state=extra_state,
            force_refusal=force_refusal,
            last_error_code=last_error_code,
            last_error_message=last_error_message,
        )
        if patch.get("status") == "ok" and working_memory.data_objects:
            fallback_text = deps.data_executor.format_grounded_fallback_summary(
                working_memory.data_objects
            )
            patch["answer_text"] = fallback_text
            patch["grounding_passed"] = True
            patch["messages"] = [*messages, {"role": "assistant", "content": fallback_text}]
        return patch

    async def _model_node(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        question = state["question"]
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        events: list[dict[str, Any]] = list(state.get("events") or [])
        messages: list[dict[str, Any]] = list(state.get("messages") or [])
        max_context_tokens = int(state.get("max_context_tokens") or deps.max_context_tokens)
        prompt_tokens = int(state.get("prompt_tokens", 0))
        completion_tokens = int(state.get("completion_tokens", 0))
        total_tokens = int(state.get("total_tokens", 0))

        # Brake 1: max_steps
        next_step = int(state.get("step_count", 0)) + 1
        if next_step > policy.max_steps:
            return _finish_with_brake(
                brake_code=BRAKE_MAX_STEPS,
                brake_reason_text=(
                    f"Step count ({next_step}) exceeded max_steps ({policy.max_steps})."
                ),
                working_memory=working_memory,
                messages=messages,
                events=events,
                extra_state={"step_count": next_step},
            )

        composed = composer.compose(working_memory, messages, active_tools=active_tools)
        trimmed_history, _dropped = truncate_history_to_budget(
            composed.protected_messages,
            composed.history_messages,
            max_context_tokens=max_context_tokens,
            token_counter=deps.token_counter,
        )
        llm_messages = (*composed.protected_messages, *trimmed_history)

        _emit_event(
            events,
            event_type=AgentEventType.STEP_STARTED,
            trace_id=trace_id,
            session_id=session_id,
            step=next_step,
            payload={"step": next_step, "max_steps": policy.max_steps},
        )
        try:
            with trace_span(
                active_tracer,
                "llm.chat",
                attributes={
                    ATTR_DATAPILOT_TRACE_ID: trace_id,
                    "datapilot.step": next_step,
                    "gen_ai.request.model": ModelRole.REASONING.value,
                },
            ) as llm_span:
                completion = await deps.llm_router.chat(
                    ModelRole.REASONING,
                    llm_messages,
                    tools=executor.build_openai_tool_schemas(active_tools),
                )
                llm_span.set_attribute(ATTR_GEN_AI_USAGE_INPUT_TOKENS, completion.prompt_tokens)
                llm_span.set_attribute(
                    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS, completion.completion_tokens
                )
        except DataPilotError as exc:
            _emit_event(
                events,
                event_type=AgentEventType.ERROR,
                trace_id=trace_id,
                session_id=session_id,
                step=next_step,
                payload={"error_code": exc.code, "message": exc.message},
            )
            status_val: Any = "refused" if isinstance(exc, FailClosedError) else "error"
            return {
                "step_count": next_step,
                "messages": messages,
                "events": events,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "answer_text": f"模型调用失败（{exc.code}）：{exc.message}",
                "grounding_passed": False,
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
                    "function": {"name": tc.name, "arguments": tc.arguments_json},
                }
                for tc in completion.tool_calls
            ]
            messages.append(
                {
                    "role": "assistant",
                    "content": completion.content or "",
                    "tool_calls": serialized_calls,
                }
            )
            return {
                "step_count": next_step,
                "messages": messages,
                "events": events,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
                "status": "ok",
            }

        # End-of-loop post-answer 0-Token number grounding hook.
        previews = _collect_object_previews(deps, working_memory)
        with trace_span(
            active_tracer,
            "agent.grounding",
            attributes={
                ATTR_DATAPILOT_TRACE_ID: trace_id,
                "datapilot.step": next_step,
            },
        ) as g_span:
            grounding = await hook(
                deps.llm_router,
                deps.data_executor,
                question=question,
                draft_answer=completion.content,
                working_memory=working_memory,
                object_previews=previews or None,
            )
            g_span.set_attribute("datapilot.grounding_passed", grounding.grounding_passed)
        prompt_tokens += grounding.prompt_tokens
        completion_tokens += grounding.completion_tokens
        total_tokens += grounding.prompt_tokens + grounding.completion_tokens
        messages.append({"role": "assistant", "content": grounding.final_text})
        return {
            "step_count": next_step,
            "messages": messages,
            "events": events,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "answer_text": grounding.final_text,
            "grounding_passed": grounding.grounding_passed,
            "grounding_rewrite_count": grounding.grounding_rewrite_count,
            "status": "ok",
            "error_code": None,
            "error_message": None,
        }

    def _route_after_model(state: AgentGraphState) -> str:
        if state.get("status") in ("refused", "error") or state.get("brake_reason"):
            return END
        if _extract_pending_tool_calls(state.get("messages") or ()):
            return "tools"
        return END

    async def _tools_node(state: AgentGraphState) -> AgentGraphState:
        trace_id = state["trace_id"]
        session_id = state["session_id"]
        user_context = UserContext.model_validate(state["user_context"])
        working_memory = ProtectedWorkingMemory.from_state_dict(state.get("working_memory"))
        current_step = int(state.get("step_count", 0))
        messages = list(state.get("messages") or [])
        events = list(state.get("events") or [])
        charts = list(state.get("charts") or [])
        sql_logs = list(state.get("sql_logs") or [])
        sql_retry_count = int(state.get("sql_retry_count", 0))
        last_call_signature = state.get("last_call_signature")
        consecutive_repeat_count = int(state.get("consecutive_repeat_count", 0))

        for call_id, tool_name, arguments_json in _extract_pending_tool_calls(messages):
            # Brake 3: consecutive identical canonicalized tool calls
            sig = canonicalize_tool_signature(tool_name or "unknown", arguments_json)
            consecutive_repeat_count = (
                consecutive_repeat_count + 1 if last_call_signature == sig else 1
            )
            last_call_signature = sig
            if consecutive_repeat_count > policy.max_consecutive_repeats:
                return _finish_with_brake(
                    brake_code=BRAKE_MAX_CONSECUTIVE_REPEATS,
                    brake_reason_text=(
                        f"Consecutive repeat of '{tool_name}' ({consecutive_repeat_count}) "
                        f"exceeded max_consecutive_repeats ({policy.max_consecutive_repeats})."
                    ),
                    working_memory=working_memory,
                    messages=messages,
                    events=events,
                    extra_state={
                        "charts": charts,
                        "sql_logs": sql_logs,
                        "sql_retry_count": sql_retry_count,
                        "last_call_signature": last_call_signature,
                        "consecutive_repeat_count": consecutive_repeat_count,
                    },
                )

            with trace_span(
                active_tracer,
                f"tool.{tool_name or 'unknown'}",
                attributes={
                    ATTR_DATAPILOT_TRACE_ID: trace_id,
                    "datapilot.step": current_step,
                    "datapilot.tool_name": tool_name or "unknown",
                },
            ) as tool_span:
                outcome = await executor.execute_tool(
                    tool_name=tool_name,
                    arguments=arguments_json,
                    user_context=user_context,
                    session_id=session_id,
                    trace_id=trace_id,
                    step_index=current_step,
                    working_memory=working_memory,
                )
                if outcome.error_code:
                    tool_span.set_attribute(ATTR_DATAPILOT_ERROR_CODE, outcome.error_code)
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
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": outcome.tool_name,
                    "content": outcome.content,
                }
            )

            # Fail-Closed stops immediately with zero retries.
            if outcome.error_kind == "fail_closed":
                refusal_text = _format_fail_closed_refusal(
                    outcome.error_code, outcome.error_message
                )
                messages.append({"role": "assistant", "content": refusal_text})
                return {
                    "messages": messages,
                    "working_memory": working_memory.to_state_dict(),
                    "charts": charts,
                    "sql_logs": sql_logs,
                    "events": events,
                    "sql_retry_count": sql_retry_count,
                    "last_call_signature": last_call_signature,
                    "consecutive_repeat_count": consecutive_repeat_count,
                    "answer_text": refusal_text,
                    "grounding_passed": False,
                    "status": "refused",
                    "error_code": outcome.error_code,
                    "error_message": outcome.error_message,
                }

            # Brake 2: consecutive recoverable SQL retries (reset on success)
            if outcome.tool_name in _SQL_TOOLS:
                if outcome.ok:
                    sql_retry_count = 0
                elif outcome.error_kind == "recoverable":
                    sql_retry_count += 1
                    if sql_retry_count >= policy.max_sql_retries:
                        return _finish_with_brake(
                            brake_code=BRAKE_MAX_SQL_RETRIES,
                            brake_reason_text=(
                                f"SQL retry count ({sql_retry_count}) reached "
                                f"max_sql_retries ({policy.max_sql_retries})."
                            ),
                            working_memory=working_memory,
                            messages=messages,
                            events=events,
                            force_refusal=True,
                            last_error_code=outcome.error_code,
                            last_error_message=outcome.error_message,
                            extra_state={
                                "charts": charts,
                                "sql_logs": sql_logs,
                                "sql_retry_count": sql_retry_count,
                                "last_call_signature": last_call_signature,
                                "consecutive_repeat_count": consecutive_repeat_count,
                            },
                        )

        return {
            "messages": messages,
            "working_memory": working_memory.to_state_dict(),
            "charts": charts,
            "sql_logs": sql_logs,
            "events": events,
            "sql_retry_count": sql_retry_count,
            "last_call_signature": last_call_signature,
            "consecutive_repeat_count": consecutive_repeat_count,
            "status": "ok",
        }

    def _route_after_tools(state: AgentGraphState) -> str:
        if state.get("status") in ("refused", "error") or state.get("brake_reason"):
            return END
        return "model"

    builder: StateGraph[AgentGraphState, Any, Any, Any] = StateGraph(AgentGraphState)
    builder.add_node("model", _model_node)
    builder.add_node("tools", _tools_node)
    builder.add_edge(START, "model")
    builder.add_conditional_edges("model", _route_after_model, {"tools": "tools", END: END})
    builder.add_conditional_edges("tools", _route_after_tools, {"model": "model", END: END})
    return builder.compile(checkpointer=checkpointer)


__all__ = [
    "BRAKE_MAX_CONSECUTIVE_REPEATS",
    "BRAKE_MAX_SQL_RETRIES",
    "BRAKE_MAX_STEPS",
    "EventEmitter",
    "PostAnswerHook",
    "_ACTIVE_EVENT_EMITTER",
    "build_agent_graph",
    "canonicalize_tool_signature",
]
