"""SSE streaming chat route loading history from chat_turns and persisting AgentTurnResult."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sse_starlette.sse import EventSourceResponse, ServerSentEvent

from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentTurnRequest,
    AgentTurnResult,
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

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])

DEFAULT_HISTORY_TURNS = 6
_SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


class ChatStreamRequest(BaseModel):
    """Input payload for POST /api/v1/chat/stream."""

    model_config = ConfigDict(extra="forbid")

    session_id: str | None = None
    question: str = Field(min_length=1, max_length=8000)


def _json_sse(event: str, data: Mapping[str, Any]) -> ServerSentEvent:
    return ServerSentEvent(event=event, data=json.dumps(dict(data), ensure_ascii=False))


async def _load_recent_history(
    runtime: WorkbenchRuntime,
    *,
    session_id: str,
    user_id: str,
    max_turns: int = DEFAULT_HISTORY_TURNS,
) -> tuple[dict[str, Any], ...]:
    turns = await runtime.store.list_session_turns(session_id, user_id=user_id)
    history: list[dict[str, Any]] = []
    for turn in turns[-max_turns:]:
        q = turn.question.strip()
        a = turn.report_markdown.strip()
        if q:
            history.append({"role": "user", "content": q})
        if a:
            history.append({"role": "assistant", "content": a})
    return tuple(history)


async def _collect_turn_objects(
    runtime: WorkbenchRuntime,
    *,
    session_id: str,
    result_objects: tuple[DataObjectMeta, ...],
    referenced_obj_ids: list[str],
) -> list[DataObjectMeta]:
    by_id: dict[str, DataObjectMeta] = {meta.obj_id: meta for meta in result_objects}
    if runtime.lineage_manager is not None:
        try:
            records = await runtime.lineage_manager.list_session_objects(session_id)
            for rec in records:
                by_id.setdefault(rec.meta.obj_id, rec.meta)
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "collect_turn_objects_failed",
                session_id=session_id,
                error=type(exc).__name__,
            )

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


async def _stream_and_persist_turn(
    *,
    runtime: WorkbenchRuntime,
    user: UserRecord,
    session_id: str,
    session_title: str,
    is_new_session: bool,
    question: str,
    trace_id: str,
    event_stream: AsyncIterator[AgentEvent],
) -> AsyncIterator[ServerSentEvent]:
    started_perf = time.perf_counter()
    yield _json_sse(
        "session_ready",
        {"session_id": session_id, "title": session_title, "is_new": is_new_session},
    )

    sql_events: list[dict[str, Any]] = []
    chart_blocks: list[dict[str, Any]] = []
    answer_text = ""
    turn_status = "ok"
    effective_trace_id = trace_id
    turn_result: AgentTurnResult | None = None

    try:
        async for ev in event_stream:
            if ev.trace_id:
                effective_trace_id = ev.trace_id
            if ev.result is not None:
                turn_result = ev.result
            yield ServerSentEvent(event=ev.event_type.value, data=ev.model_dump_json())

            payload = ev.payload
            if ev.event_type is AgentEventType.SQL_EXECUTED:
                sql_events.append(dict(payload))
            elif ev.event_type is AgentEventType.CHART_BLOCK:
                chart_blocks.append(dict(payload))
            elif ev.event_type is AgentEventType.FINAL_REPORT:
                st = payload.get("status")
                if isinstance(st, str) and st.strip():
                    turn_status = st.strip()
                ans = payload.get("answer_text")
                if isinstance(ans, str):
                    answer_text = ans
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

    # Prefer authoritative AgentTurnResult carried on the terminal event.
    result_objects: tuple[DataObjectMeta, ...] = ()
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    if turn_result is not None:
        effective_trace_id = turn_result.trace_id or effective_trace_id
        turn_status = turn_result.status
        answer_text = turn_result.answer_text or answer_text
        if turn_result.sql_logs:
            sql_events = [item.model_dump(mode="json") for item in turn_result.sql_logs]
        if turn_result.charts:
            chart_blocks = [item.model_dump(mode="json") for item in turn_result.charts]
        result_objects = turn_result.data_objects
        prompt_tokens = turn_result.prompt_tokens
        completion_tokens = turn_result.completion_tokens
        total_tokens = turn_result.total_tokens or (prompt_tokens + completion_tokens)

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
        result_objects=result_objects,
        referenced_obj_ids=referenced_obj_ids,
    )
    active_obj_ids = list(
        dict.fromkeys([*referenced_obj_ids, *(meta.obj_id for meta in turn_objects)])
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

    saved_turn = await runtime.store.save_chat_turn(
        session_id=session_id,
        user_id=user.id,
        question=question,
        trace_id=effective_trace_id,
        requested_mode="standard",
        resolved_mode="standard",
        status=turn_status,
        summary_text=answer_text[:240],
        report_markdown=answer_text,
        is_report=bool(chart_blocks),
        sql_events=sql_events,
        chart_blocks=chart_blocks,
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
    """Start or continue a chat session and stream AgentEvent lifecycle over SSE."""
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
        history = await _load_recent_history(
            runtime, session_id=session.session_id, user_id=user.id
        )
        is_new_session = False
    else:
        session = await runtime.store.create_chat_session(
            user_id=user.id,
            dept_id=user_context.dept_id,
            title=clean_question[:80],
            last_mode="standard",
        )
        history = ()
        is_new_session = True

    trace_id = uuid.uuid4().hex
    turn_request = AgentTurnRequest(
        session_id=session.session_id,
        question=clean_question,
        user_context=user_context,
        history=history,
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
            trace_id=trace_id,
            event_stream=event_stream,
        ),
        headers=_SSE_HEADERS,
    )


__all__ = [
    "ChatStreamRequest",
    "DEFAULT_HISTORY_TURNS",
    "router",
]
