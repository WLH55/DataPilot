"""Agent ask, step-level SSE stream, object rows pagination, and session/report history routes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from decimal import Decimal
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from datapilot.agent.runner import cancel_pending_ask
from datapilot.api.deps import AgentActorDep, ServicesDep, build_agent_runner, require_admin_auth
from datapilot.api.responses import ApiResponse, get_request_id, ok
from datapilot.api.routes.playground import _normalize_rls_filters
from datapilot.api.schemas import (
    AgentAskRequest,
    AgentAskResponse,
    AgentSessionDetailResponse,
    ObjectRowsResponse,
    ReportListItem,
    ReportListResponse,
    SessionListItem,
    SessionListResponse,
    serialize_value,
)
from datapilot.core.contracts import (
    AgentEvent,
    GuardrailLane,
    check_object_invalidation_reason,
)
from datapilot.core.errors import (
    ConfigurationError,
    ConflictError,
    DataObjectExpiredError,
    DataPilotError,
    ForbiddenError,
    NotFoundError,
)
from datapilot.data.parquet_store import validate_parquet_ids, validate_session_id
from datapilot.llm.chat import LlmError
from datapilot.llm.embedding import EmbeddingError
from datapilot.observability import get_logger
from datapilot.semantic.retriever import AccessScope

logger = get_logger(__name__)

SSE_HEARTBEAT_SECONDS = 15.0
_ACTIVE_STREAM_TASKS: set[asyncio.Task[Any]] = set()

router = APIRouter(
    prefix="/api/v1/agent",
    tags=["agent"],
    dependencies=[Depends(require_admin_auth)],
)


def _build_access_scope(body: AgentAskRequest) -> AccessScope:
    return AccessScope(
        allowed_table_refs=(
            frozenset(body.allowed_table_refs) if body.allowed_table_refs is not None else None
        ),
        can_view_masked=body.can_view_masked,
        can_view_confidential=body.can_view_confidential,
        rls_filters=_normalize_rls_filters(body.rls_filters),
        rls_bypass=body.rls_bypass,
    )


def _map_stream_exception(exc: Exception, *, request_id: str | None) -> tuple[str, str]:
    if isinstance(exc, ConflictError):
        return "CONFLICT", str(exc)
    if isinstance(exc, ForbiddenError):
        return "FORBIDDEN", str(exc)
    if isinstance(exc, NotFoundError):
        return "NOT_FOUND", str(exc)
    if isinstance(exc, DataObjectExpiredError):
        return "DATA_OBJECT_EXPIRED", str(exc)
    if isinstance(exc, ConfigurationError):
        return "SERVICE_UNAVAILABLE", str(exc)
    if isinstance(exc, LlmError):
        return "UPSTREAM_LLM_ERROR", str(exc)
    if isinstance(exc, EmbeddingError):
        return "UPSTREAM_EMBEDDING_ERROR", str(exc)
    if isinstance(exc, (DataPilotError, ValueError)):
        return "BAD_REQUEST", str(exc)
    logger.error(
        "agent.stream.unhandled_exception",
        request_id=request_id,
        error_type=type(exc).__name__,
        exc_info=True,
    )
    return "INTERNAL_ERROR", "流式分析过程中发生服务器内部错误，请稍后重试"


def _row_sort_key(value: Any) -> tuple[int, float | str]:
    if isinstance(value, bool):
        return (1, int(value))
    if isinstance(value, (int, float)):
        return (0, float(value))
    if isinstance(value, Decimal):
        return (0, float(value))
    return (2, str(value).casefold())


def _sort_rows(
    rows: Sequence[dict[str, Any]],
    sort_by: str,
    sort_dir: Literal["asc", "desc"],
) -> list[dict[str, Any]]:
    non_null = [r for r in rows if r.get(sort_by) is not None]
    nulls = [r for r in rows if r.get(sort_by) is None]
    non_null.sort(key=lambda r: _row_sort_key(r.get(sort_by)), reverse=(sort_dir == "desc"))
    return [*non_null, *nulls]


@router.post("/ask", response_model=ApiResponse[AgentAskResponse])
async def agent_ask(
    body: AgentAskRequest,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[AgentAskResponse]:
    """Execute one Agent turn with Fail-Closed RLS, privacy defaults, and multi-turn PG session."""
    scope = _build_access_scope(body)
    runner = build_agent_runner(services)
    result = await runner.run(
        body.question,
        access_scope=scope,
        domain_code=body.domain_code,
        reference_date=body.reference_date,
        session_id=body.session_id,
        actor=actor,
        mode=body.mode,
        enable_visualization=body.enable_visualization,
        force_visualization=body.force_visualization,
    )
    return ok(
        AgentAskResponse(
            session_id=result.session_id,
            answer=result.answer,
            model=result.model,
            steps=result.steps,
            status=result.status,
            pending_ask=serialize_value(result.pending_ask),
            judge_review=serialize_value(result.judge_review),
            grounding_passed=result.grounding_passed,
            grounding_severity=result.grounding_severity,
            grounding_retries=result.grounding_retries,
            grounding_fallback_used=result.grounding_fallback_used,
            brake_triggered=result.brake_triggered,
            report_blocks=serialize_value(result.report_blocks),
            data_objects=serialize_value(result.data_objects),
            events=serialize_value(result.events),
            usage={
                "prompt_tokens": result.prompt_tokens,
                "completion_tokens": result.completion_tokens,
                "total_tokens": result.total_tokens,
            },
        )
    )


@router.post("/ask/stream")
async def agent_ask_stream(
    body: AgentAskRequest,
    request: Request,
    services: ServicesDep,
    actor: AgentActorDep,
) -> StreamingResponse:
    """Stream step-level Agent progress, report blocks, and post-grounding final via SSE."""
    scope = _build_access_scope(body)
    runner = build_agent_runner(services)
    request_id = get_request_id(request)
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()

    async def _on_event(ev: AgentEvent) -> None:
        if ev.kind == "final":
            return
        payload: dict[str, Any] = {
            "step": ev.step,
            "message": ev.message,
            "tool_name": ev.tool_name,
            "tool_call_id": ev.tool_call_id,
        }
        for key, value in ev.data.items():
            if key not in payload:
                payload[key] = serialize_value(value)
        await queue.put((ev.kind, payload))

    async def _run_turn() -> None:
        try:
            result = await runner.run(
                body.question,
                access_scope=scope,
                domain_code=body.domain_code,
                reference_date=body.reference_date,
                session_id=body.session_id,
                actor=actor,
                mode=body.mode,
                enable_visualization=body.enable_visualization,
                force_visualization=body.force_visualization,
                on_event=_on_event,
            )
            if result.status == "waiting_user":
                return
            await queue.put(
                (
                    "final",
                    {
                        "session_id": result.session_id,
                        "answer": result.answer,
                        "report_blocks": serialize_value(result.report_blocks),
                        "data_objects": serialize_value(result.data_objects),
                        "judge_review": serialize_value(result.judge_review),
                        "grounding_passed": result.grounding_passed,
                        "grounding_severity": result.grounding_severity,
                        "grounding_retries": result.grounding_retries,
                        "grounding_fallback_used": result.grounding_fallback_used,
                        "brake_triggered": result.brake_triggered,
                        "steps": result.steps,
                        "model": result.model,
                        "usage": {
                            "prompt_tokens": result.prompt_tokens,
                            "completion_tokens": result.completion_tokens,
                            "total_tokens": result.total_tokens,
                        },
                    },
                )
            )
        except Exception as exc:
            err_code, err_msg = _map_stream_exception(exc, request_id=request_id)
            await queue.put(
                (
                    "error",
                    {
                        "code": err_code,
                        "message": err_msg,
                        "request_id": request_id,
                    },
                )
            )
        finally:
            await queue.put(None)

    task = asyncio.create_task(_run_turn())
    _ACTIVE_STREAM_TASKS.add(task)
    task.add_done_callback(_ACTIVE_STREAM_TASKS.discard)

    async def _event_stream() -> AsyncIterator[str]:
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                if item is None:
                    break
                event_name, payload = item
                data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                yield f"event: {event_name}\ndata: {data_json}\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            return

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/sessions", response_model=ApiResponse[SessionListResponse])
async def list_agent_sessions(
    services: ServicesDep,
    actor: AgentActorDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ApiResponse[SessionListResponse]:
    """List actor-owned conversation sessions ordered by updated_at DESC."""
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    items, total = await services.session_store.list_sessions(
        actor=actor,
        limit=limit,
        offset=offset,
    )
    return ok(
        SessionListResponse(
            items=[SessionListItem(**item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        )
    )


@router.get("/sessions/{session_id}", response_model=ApiResponse[AgentSessionDetailResponse])
async def get_agent_session(
    session_id: str,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[AgentSessionDetailResponse]:
    """Read-only inspection of one session's metadata, raw turns, and DataObject lineage."""
    validated_sid = validate_session_id(session_id)
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    detail = await services.session_store.get_session_detail(validated_sid, actor=actor)
    return ok(
        AgentSessionDetailResponse(
            session_id=detail.session_id,
            actor=detail.actor,
            domain_code=detail.domain_code,
            status=detail.status,
            version=detail.version,
            access_scope_hash=detail.access_scope_hash,
            visible_table_refs=list(detail.visible_table_refs),
            compression_summary=detail.compression_summary,
            created_at=detail.created_at.isoformat() if detail.created_at else None,
            updated_at=detail.updated_at.isoformat() if detail.updated_at else None,
            turns=serialize_value(detail.turns),
            data_objects=serialize_value(detail.data_objects),
            pending_ask=serialize_value(detail.pending_ask),
        )
    )


@router.post("/sessions/{session_id}/cancel-ask", response_model=ApiResponse[dict[str, Any]])
async def cancel_agent_pending_ask(
    session_id: str,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[dict[str, Any]]:
    """Cancel an active waiting_user outline pause and close its pending ask_user tool call."""
    validated_sid = validate_session_id(session_id)
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    state = await cancel_pending_ask(services.session_store, validated_sid, actor=actor)
    return ok(
        {
            "session_id": validated_sid,
            "status": state.status,
            "cancelled": True,
        }
    )


@router.delete("/sessions/{session_id}", response_model=ApiResponse[dict[str, Any]])
async def delete_agent_session(
    session_id: str,
    services: ServicesDep,
    actor: AgentActorDep,
) -> ApiResponse[dict[str, Any]]:
    """Delete an actor-owned session from PG (cascading turns/objects) and clean local Parquet."""
    validated_sid = validate_session_id(session_id)
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    await services.session_store.delete_session(validated_sid, actor=actor)
    if services.parquet_store is not None:
        await asyncio.to_thread(services.parquet_store.delete_session, validated_sid)
    return ok({"session_id": validated_sid, "deleted": True})


@router.get("/reports", response_model=ApiResponse[ReportListResponse])
async def list_agent_reports(
    services: ServicesDep,
    actor: AgentActorDep,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> ApiResponse[ReportListResponse]:
    """List actor-owned turns that generated visual reports ordered by created_at DESC."""
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")
    items, total = await services.session_store.list_reports(
        actor=actor,
        limit=limit,
        offset=offset,
    )
    return ok(
        ReportListResponse(
            items=[ReportListItem(**item) for item in items],
            total=total,
            limit=limit,
            offset=offset,
        )
    )


@router.get(
    "/sessions/{session_id}/objects/{obj_id}/rows",
    response_model=ApiResponse[ObjectRowsResponse],
)
async def get_object_rows(
    session_id: str,
    obj_id: str,
    services: ServicesDep,
    actor: AgentActorDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=500),
    sort_by: str | None = Query(default=None),
    sort_dir: Literal["asc", "desc"] = Query(default="asc"),
) -> ApiResponse[ObjectRowsResponse]:
    """Return paginated raw numeric rows + value_labels from frozen PG snapshot or live Parquet."""
    sid, oid = validate_parquet_ids(session_id, obj_id)
    if services.session_store is None:
        raise ConfigurationError("会话持久化存储尚未初始化")

    frozen = await services.session_store.load_frozen_object(sid, oid, actor=actor)
    if frozen is not None:
        source: Literal["frozen_snapshot", "parquet"] = "frozen_snapshot"
        all_rows = [dict(r) for r in (frozen.get("rows") or ()) if isinstance(r, Mapping)]
        columns = [dict(c) for c in (frozen.get("columns") or ()) if isinstance(c, Mapping)]
        raw_vl = frozen.get("value_labels")
        value_labels: dict[str, dict[str, str]] = (
            {
                str(col_k): {str(rk): str(rv) for rk, rv in labels.items()}
                for col_k, labels in raw_vl.items()
                if isinstance(labels, Mapping)
            }
            if isinstance(raw_vl, Mapping)
            else {}
        )
        is_truncated = bool(frozen.get("is_truncated", False))
        raw_frozen_at = frozen.get("frozen_at")
        frozen_at = str(raw_frozen_at) if raw_frozen_at is not None else None
        raw_lane = str(frozen.get("lane", "green"))
        lane: GuardrailLane = "yellow" if raw_lane == "yellow" else "green"
        yellow_reasons = [str(x) for x in (frozen.get("yellow_reasons") or ())]
        sql_text = str(frozen.get("sql", ""))
    else:
        detail = await services.session_store.get_session_detail(sid, actor=actor)
        meta = next((o for o in detail.data_objects if o.obj_id == oid), None)
        if meta is None:
            raise NotFoundError(f"会话 '{sid}' 下不存在数据对象 '{oid}'")

        tracked_refs = sorted(set(meta.referenced_tables) | set(meta.watermark_snapshot.keys()))
        live_watermarks: dict[str, str | None] = {}
        if tracked_refs:
            states = await services.warehouse_store.list_table_states(table_refs=tracked_refs)
            by_ref = {s.table_ref: s.watermark_date for s in states}
            live_watermarks = {ref: by_ref.get(ref) for ref in tracked_refs}

        inv_reason = check_object_invalidation_reason(meta, current_watermarks=live_watermarks)
        if inv_reason is not None:
            raise DataObjectExpiredError(
                f"数据对象 '{oid}' 已失效（原因: {inv_reason}），请重新发起查询"
            )
        if services.parquet_store is None or not await asyncio.to_thread(
            services.parquet_store.exists, sid, oid
        ):
            raise DataObjectExpiredError(f"数据对象 '{oid}' 的临时缓存文件已过期清理，请重新查询")

        raw_rows = await asyncio.to_thread(services.parquet_store.read_rows, sid, oid)
        all_rows = cast(list[dict[str, Any]], serialize_value(raw_rows))
        columns = cast(list[dict[str, Any]], serialize_value(meta.columns))
        value_labels = {}
        domain_code = meta.domain_code or detail.domain_code
        if domain_code and any(c.table_ref and c.column_name for c in meta.columns):
            snap = await services.asset_store.get_active_release(domain_code)
            if snap is not None:
                anchors_by_col: dict[tuple[str, str], dict[str, str]] = {}
                for anchor in snap.package.value_anchors:
                    anchors_by_col.setdefault(
                        (anchor.table_ref, anchor.column_name.casefold()), {}
                    )[anchor.raw_value] = anchor.label
                for col in meta.columns:
                    if col.table_ref and col.column_name:
                        labels = anchors_by_col.get((col.table_ref, col.column_name.casefold()))
                        if labels:
                            value_labels[col.key] = dict(labels)
        source = "parquet"
        is_truncated = meta.is_truncated
        frozen_at = None
        lane = meta.lane
        yellow_reasons = list(meta.yellow_reasons)
        sql_text = meta.sql

    valid_keys = {str(c["key"]) for c in columns if "key" in c}
    cleaned_sort_by = (sort_by or "").strip()
    ordered_rows = (
        _sort_rows(all_rows, cleaned_sort_by, sort_dir)
        if cleaned_sort_by and cleaned_sort_by in valid_keys
        else all_rows
    )
    page_rows = ordered_rows[offset : offset + limit]

    return ok(
        ObjectRowsResponse(
            session_id=sid,
            obj_id=oid,
            source=source,
            frozen_at=frozen_at,
            columns=columns,
            rows=page_rows,
            value_labels=value_labels,
            total_rows=len(ordered_rows),
            offset=offset,
            limit=limit,
            is_truncated=is_truncated,
            lane=lane,
            yellow_reasons=yellow_reasons,
            sql=sql_text,
        )
    )
