"""SSE streaming chat and HITL resume routes with automatic turn, snapshot, and provenance save."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentTurnRequest,
    AskUserDecision,
    OutlineDecision,
    ProtectedWorkingMemory,
    RequestedMode,
)
from datapilot.api.deps import (
    WorkbenchRuntime,
    get_current_user_context,
    get_runtime,
    require_active_user,
    require_csrf,
)
from datapilot.api.rbac import UserRecord
from datapilot.api.routes_workbench import serialize_chat_turn
from datapilot.core.contracts import DataObjectMeta
from datapilot.core.errors import DataPilotError
from datapilot.core.security import UserContext
from datapilot.memory.models import PreferenceScope

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


class ChatStreamRequest(BaseModel):
    """Input payload for POST /api/v1/chat/stream matching web/src/lib/types.ts."""

    model_config = ConfigDict(extra="forbid")

    session_id: str | None = None
    question: str = Field(min_length=1, max_length=8000)
    mode: RequestedMode = "auto"
    auto_approve_outline: bool = False
    current_instructions: dict[str, Any] = Field(default_factory=dict)


class ChatResumeRequest(BaseModel):
    """Input payload for POST /api/v1/chat/resume/stream matching web/src/lib/types.ts."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=200)
    interrupt_kind: Literal["outline_interrupt", "ask_user_interrupt"] | None = None
    outline_decision: OutlineDecision | None = None
    ask_user_decision: AskUserDecision | None = None

    @model_validator(mode="after")
    def _require_single_decision(self) -> ChatResumeRequest:
        has_outline = self.outline_decision is not None
        has_ask = self.ask_user_decision is not None
        if has_outline == has_ask:
            raise ValueError("Provide exactly one of 'outline_decision' or 'ask_user_decision'.")
        if self.interrupt_kind == "outline_interrupt" and not has_outline:
            raise ValueError("interrupt_kind='outline_interrupt' requires outline_decision.")
        if self.interrupt_kind == "ask_user_interrupt" and not has_ask:
            raise ValueError("interrupt_kind='ask_user_interrupt' requires ask_user_decision.")
        return self


def _json_sse(event: str, data: Mapping[str, Any]) -> ServerSentEvent:
    return ServerSentEvent(event=event, data=json.dumps(dict(data), ensure_ascii=False))


def _build_pending_interrupt_record(
    *,
    event_type: Literal["outline_interrupt", "ask_user_interrupt"],
    payload: Mapping[str, Any],
    trace_id: str,
    question: str,
    requested_mode: str,
    resolved_mode: str,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "kind": event_type,
        "event_type": event_type,
        "trace_id": trace_id,
        "question": question,
        "requested_mode": requested_mode,
        "resolved_mode": resolved_mode,
        "payload": dict(payload),
    }
    if event_type == "outline_interrupt":
        outline = payload.get("outline")
        record["outline"] = dict(outline) if isinstance(outline, Mapping) else None
    else:
        record["ask_user"] = {
            "question": str(payload.get("question") or ""),
            "options": list(payload.get("options") or ()),
            "reason": str(payload.get("reason") or ""),
        }
    return record


async def _read_graph_state_values(orchestrator: Any, session_id: str) -> dict[str, Any]:
    graph = getattr(orchestrator, "graph", None)
    aget_state = getattr(graph, "aget_state", None)
    if not callable(aget_state):
        return {}
    try:
        snapshot = await aget_state({"configurable": {"thread_id": session_id}})
    except Exception:
        return {}
    values = getattr(snapshot, "values", None)
    return dict(values) if isinstance(values, Mapping) else {}


async def _collect_turn_objects(
    runtime: WorkbenchRuntime,
    *,
    session_id: str,
    state_values: Mapping[str, Any],
    referenced_obj_ids: list[str],
) -> list[DataObjectMeta]:
    by_id: dict[str, DataObjectMeta] = {}
    raw_wm = state_values.get("working_memory")
    if isinstance(raw_wm, Mapping) and raw_wm:
        try:
            wm = ProtectedWorkingMemory.from_state_dict(raw_wm)
            for meta in wm.active_data_objects():
                by_id[meta.obj_id] = meta
        except Exception:
            pass

    if runtime.lineage_manager is not None:
        try:
            records = await runtime.lineage_manager.list_session_objects(session_id)
            for rec in records:
                by_id.setdefault(rec.meta.obj_id, rec.meta)
        except Exception:
            pass

    ordered: list[DataObjectMeta] = []
    seen: set[str] = set()
    for obj_id in referenced_obj_ids:
        found = by_id.get(obj_id)
        if found is not None and obj_id not in seen:
            seen.add(obj_id)
            ordered.append(found)
    for obj_id, item in by_id.items():
        if obj_id not in seen:
            seen.add(obj_id)
            ordered.append(item)
    return ordered


async def _hydrate_proposed_preferences(
    runtime: WorkbenchRuntime,
    *,
    raw_items: list[Any],
    user_id: str,
) -> list[Any]:
    if not raw_items or runtime.preference_manager is None:
        return list(raw_items)
    hydrated: list[Any] = []
    for item in raw_items:
        if isinstance(item, str) and item.strip():
            pref = await runtime.preference_manager.get(item.strip())
            if pref is not None and pref.scope is PreferenceScope.USER and pref.owner_id == user_id:
                hydrated.append(pref.model_dump(mode="json"))
                continue
        hydrated.append(item)
    return hydrated


async def _stream_and_persist_turn(
    *,
    runtime: WorkbenchRuntime,
    user: UserRecord,
    session_id: str,
    session_title: str,
    is_new_session: bool,
    question: str,
    requested_mode: str,
    initial_resolved_mode: str,
    trace_id: str,
    event_stream: AsyncIterator[AgentEvent],
) -> AsyncIterator[ServerSentEvent]:
    started_perf = time.perf_counter()
    yield _json_sse(
        "session_ready",
        {"session_id": session_id, "title": session_title, "is_new": is_new_session},
    )

    resolved_mode = initial_resolved_mode
    sql_events: list[dict[str, Any]] = []
    chart_blocks: list[dict[str, Any]] = []
    answer_text = ""
    turn_status = "ok"
    judge_status = "skipped"
    risk_banner: str | None = None
    interrupt_kind: Literal["outline_interrupt", "ask_user_interrupt"] | None = None
    interrupt_payload: dict[str, Any] | None = None
    effective_trace_id = trace_id

    try:
        async for ev in event_stream:
            if ev.trace_id:
                effective_trace_id = ev.trace_id
            yield ServerSentEvent(event=ev.event_type.value, data=ev.model_dump_json())

            payload = ev.payload
            if ev.event_type is AgentEventType.MODE_SELECTED:
                mode_val = payload.get("resolved_mode")
                if mode_val in ("fast", "deep"):
                    resolved_mode = str(mode_val)
            elif ev.event_type is AgentEventType.SQL_EXECUTED:
                sql_events.append(dict(payload))
            elif ev.event_type is AgentEventType.CHART_BLOCK:
                chart_blocks.append(dict(payload))
            elif ev.event_type is AgentEventType.VERIFICATION_STATUS:
                js = payload.get("judge_status")
                if isinstance(js, str) and js.strip():
                    judge_status = js.strip()
            elif ev.event_type is AgentEventType.OUTLINE_INTERRUPT:
                interrupt_kind = "outline_interrupt"
                interrupt_payload = dict(payload)
            elif ev.event_type is AgentEventType.ASK_USER_INTERRUPT:
                interrupt_kind = "ask_user_interrupt"
                interrupt_payload = dict(payload)
            elif ev.event_type is AgentEventType.FINAL_REPORT:
                st = payload.get("status")
                if isinstance(st, str) and st.strip():
                    turn_status = st.strip()
                ans = payload.get("answer_text")
                if isinstance(ans, str):
                    answer_text = ans
                js = payload.get("judge_status")
                if isinstance(js, str) and js.strip():
                    judge_status = js.strip()
                rb = payload.get("risk_banner")
                risk_banner = str(rb) if isinstance(rb, str) and rb.strip() else None
            elif ev.event_type is AgentEventType.ERROR:
                turn_status = "error"
                msg = payload.get("message")
                if isinstance(msg, str) and msg.strip() and not answer_text:
                    answer_text = msg.strip()
    except asyncio.CancelledError:
        raise
    except DataPilotError as exc:
        turn_status = "error"
        answer_text = answer_text or f"执行失败（{exc.code}）：{exc.message}"
        yield _json_sse("error", {"error_code": exc.code, "message": exc.message})
    except Exception:
        turn_status = "error"
        safe_msg = "分析执行出现内部异常，请稍后重试。"
        answer_text = answer_text or safe_msg
        yield _json_sse("error", {"error_code": "INTERNAL_ERROR", "message": safe_msg})

    # If paused at an outline or ask_user interrupt, persist pending state on session and exit.
    if interrupt_kind is not None and interrupt_payload is not None:
        pending_record = _build_pending_interrupt_record(
            event_type=interrupt_kind,
            payload=interrupt_payload,
            trace_id=effective_trace_id,
            question=question,
            requested_mode=requested_mode,
            resolved_mode=resolved_mode,
        )
        await runtime.store.update_chat_session(
            session_id,
            user_id=user.id,
            last_mode=requested_mode,
            status="interrupted",
            pending_interrupt_json=pending_record,
        )
        return

    # Terminal completion: reconcile checkpoint state, freeze snapshots & provenance, and save turn.
    state_values = await _read_graph_state_values(runtime.orchestrator, session_id)
    if state_values:
        state_sql = state_values.get("sql_logs")
        if isinstance(state_sql, list) and len(state_sql) > len(sql_events):
            sql_events = [dict(item) for item in state_sql if isinstance(item, Mapping)]
        state_charts = state_values.get("charts")
        if isinstance(state_charts, list) and len(state_charts) > len(chart_blocks):
            chart_blocks = [dict(item) for item in state_charts if isinstance(item, Mapping)]
        state_mode = state_values.get("resolved_mode")
        if state_mode in ("fast", "deep"):
            resolved_mode = str(state_mode)
        if not answer_text and isinstance(state_values.get("answer_text"), str):
            answer_text = str(state_values["answer_text"])
        if risk_banner is None and isinstance(state_values.get("risk_banner"), str):
            raw_rb = str(state_values["risk_banner"]).strip()
            risk_banner = raw_rb or None

    raw_proposed = state_values.get("proposed_preferences")
    proposed_items = await _hydrate_proposed_preferences(
        runtime,
        raw_items=list(raw_proposed) if isinstance(raw_proposed, list) else [],
        user_id=user.id,
    )

    referenced_obj_ids: list[str] = []
    seen_obj_ids: set[str] = set()
    for block in chart_blocks:
        spec = block.get("spec")
        if isinstance(spec, Mapping):
            oid = str(spec.get("obj_id") or "").strip()
            if oid and oid not in seen_obj_ids:
                seen_obj_ids.add(oid)
                referenced_obj_ids.append(oid)
    for sql_ev in sql_events:
        oid = str(sql_ev.get("obj_id") or "").strip()
        if oid and oid not in seen_obj_ids:
            seen_obj_ids.add(oid)
            referenced_obj_ids.append(oid)

    turn_objects = await _collect_turn_objects(
        runtime,
        session_id=session_id,
        state_values=state_values,
        referenced_obj_ids=referenced_obj_ids,
    )
    active_obj_ids = list(
        dict.fromkeys([*referenced_obj_ids, *(meta.obj_id for meta in turn_objects)])
    )
    chart_snapshots = runtime.store.build_chart_snapshots(
        turn_objects,
        target_obj_ids=active_obj_ids,
    )
    provenance_entries = runtime.store.build_number_provenance(answer_text, turn_objects)

    prompt_tokens = int(state_values.get("prompt_tokens", 0) or 0)
    completion_tokens = int(state_values.get("completion_tokens", 0) or 0)
    total_tokens = int(state_values.get("total_tokens", 0) or 0) or (
        prompt_tokens + completion_tokens
    )
    token_usage = (
        {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        if total_tokens > 0
        else {}
    )
    latency_ms = round((time.perf_counter() - started_perf) * 1000.0, 2)

    is_report = bool(chart_blocks) or (resolved_mode == "deep" and turn_status == "ok")
    saved_turn = await runtime.store.save_chat_turn(
        session_id=session_id,
        user_id=user.id,
        question=question,
        trace_id=effective_trace_id,
        requested_mode=requested_mode,
        resolved_mode=resolved_mode,
        status=turn_status,
        summary_text=answer_text[:240],
        report_markdown=answer_text,
        is_report=is_report,
        judge_status=judge_status,
        risk_banner=risk_banner,
        sql_events=sql_events,
        chart_blocks=chart_blocks,
        chart_snapshots=chart_snapshots,
        provenance=provenance_entries,
        proposed_preferences=proposed_items,
        active_obj_ids=active_obj_ids,
        token_usage=token_usage,
        latency_ms=latency_ms,
    )
    turn_dto = serialize_chat_turn(saved_turn).model_dump(mode="json")
    yield _json_sse(
        "turn_saved",
        {
            "turn_id": saved_turn.id,
            "session_id": saved_turn.session_id,
            "is_report": saved_turn.is_report,
            "report_title": saved_turn.report_title,
            "status": saved_turn.status,
            "provenance": turn_dto["provenance"],
            "turn": turn_dto,
        },
    )


@router.post("/stream", dependencies=[Depends(require_csrf)])
async def stream_chat(
    body: ChatStreamRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    user_context: Annotated[UserContext, Depends(get_current_user_context)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> EventSourceResponse:
    """Start or continue a workbench chat session and stream AgentEvent lifecycle over SSE."""
    clean_question = body.question.strip()
    if not clean_question:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "INVALID_QUESTION", "message": "问题内容不能为空。"},
        )
    if runtime.orchestrator is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ORCHESTRATOR_NOT_CONFIGURED",
                "message": "分析编排引擎尚未初始化。",
            },
        )

    if body.session_id and body.session_id.strip():
        session = await runtime.store.get_chat_session(body.session_id.strip(), user_id=user.id)
        if session is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
            )
        is_new_session = False
    else:
        session = await runtime.store.create_chat_session(
            user_id=user.id,
            dept_id=user_context.dept_id,
            title=clean_question[:80],
            last_mode=body.mode,
        )
        is_new_session = True

    trace_id = uuid.uuid4().hex
    turn_request = AgentTurnRequest(
        session_id=session.session_id,
        question=clean_question,
        user_context=user_context,
        mode=body.mode,
        current_instructions=body.current_instructions,
        auto_approve_outline=body.auto_approve_outline,
    )
    event_stream = runtime.orchestrator.run_stream(turn_request, trace_id=trace_id)
    return EventSourceResponse(
        _stream_and_persist_turn(
            runtime=runtime,
            user=user,
            session_id=session.session_id,
            session_title=session.title,
            is_new_session=is_new_session,
            question=clean_question,
            requested_mode=body.mode,
            initial_resolved_mode="deep" if body.mode == "deep" else "fast",
            trace_id=trace_id,
            event_stream=event_stream,
        ),
        headers=_SSE_HEADERS,
    )


@router.post("/resume/stream", dependencies=[Depends(require_csrf)])
async def resume_chat_stream(
    body: ChatResumeRequest,
    user: Annotated[UserRecord, Depends(require_active_user)],
    user_context: Annotated[UserContext, Depends(get_current_user_context)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> EventSourceResponse:
    """Resume an owned paused HITL outline or ask_user interrupt and stream events over SSE."""
    if runtime.orchestrator is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "ORCHESTRATOR_NOT_CONFIGURED",
                "message": "分析编排引擎尚未初始化。",
            },
        )

    session = await runtime.store.get_chat_session(body.session_id.strip(), user_id=user.id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
        )
    pending = session.pending_interrupt_json
    if not isinstance(pending, Mapping):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "NO_PENDING_INTERRUPT",
                "message": "当前会话没有待确认的中断任务。",
            },
        )

    pending_kind = str(pending.get("kind") or pending.get("event_type") or "").strip().lower()
    if "outline" in pending_kind and body.outline_decision is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "INVALID_RESUME_PAYLOAD",
                "message": "当前待确认任务为分析大纲，请提交 outline_decision。",
            },
        )
    if "ask_user" in pending_kind and body.ask_user_decision is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "INVALID_RESUME_PAYLOAD",
                "message": "当前待确认任务为澄清提问，请提交 ask_user_decision。",
            },
        )

    resume_payload: OutlineDecision | AskUserDecision
    if body.outline_decision is not None:
        resume_payload = body.outline_decision
    elif body.ask_user_decision is not None:
        resume_payload = body.ask_user_decision
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "INVALID_RESUME_PAYLOAD",
                "message": "Missing resume decision.",
            },
        )

    orig_trace_id = str(pending.get("trace_id") or "").strip() or uuid.uuid4().hex
    orig_question = str(pending.get("question") or "").strip() or session.title or "深度分析"
    orig_requested_mode = str(pending.get("requested_mode") or session.last_mode or "deep")
    orig_resolved_mode = str(pending.get("resolved_mode") or "deep")

    event_stream = runtime.orchestrator.resume_stream(
        session_id=session.session_id,
        resume_payload=resume_payload,
        trace_id=orig_trace_id,
        user_context=user_context,
    )
    return EventSourceResponse(
        _stream_and_persist_turn(
            runtime=runtime,
            user=user,
            session_id=session.session_id,
            session_title=session.title,
            is_new_session=False,
            question=orig_question,
            requested_mode=orig_requested_mode,
            initial_resolved_mode=orig_resolved_mode,
            trace_id=orig_trace_id,
            event_stream=event_stream,
        ),
        headers=_SSE_HEADERS,
    )


__all__ = [
    "ChatResumeRequest",
    "ChatStreamRequest",
    "router",
]
