"""Workbench routes for sessions, object rows, and catalog summary."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from datapilot.api.deps import (
    WorkbenchRuntime,
    get_current_user_context,
    get_runtime,
    require_active_user,
    require_csrf,
)
from datapilot.api.rbac import UserRecord
from datapilot.api.store import (
    ChatSessionRecord,
    ObjectRowsPayload,
)
from datapilot.api.store import (
    ChatTurnRecord as StoreChatTurnRecord,
)
from datapilot.core.contracts import Additivity
from datapilot.core.errors import FailClosedError
from datapilot.core.security import UserContext

router = APIRouter(prefix="/api/v1", tags=["workbench"])


class ChatTurnResponse(BaseModel):
    """Frontend-aligned persisted chat turn contract matching web/src/lib/types.ts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    session_id: str
    user_id: str
    turn_index: int
    trace_id: str
    question: str
    requested_mode: str
    resolved_mode: str
    status: str
    summary_text: str
    report_markdown: str
    is_report: bool
    report_title: str
    judge_status: str
    risk_banner: str | None = None
    sql_events: list[dict[str, Any]] = Field(default_factory=list)
    chart_blocks: list[dict[str, Any]] = Field(default_factory=list)
    provenance: list[dict[str, Any]] = Field(default_factory=list)
    proposed_preferences: list[Any] = Field(default_factory=list)
    active_obj_ids: list[str] = Field(default_factory=list)
    token_usage: dict[str, Any] = Field(default_factory=dict)
    latency_ms: float = 0.0
    created_at: datetime


class ChatSessionSummaryResponse(BaseModel):
    """Sidebar session item."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    title: str
    last_mode: str
    status: str
    pending_interrupt: dict[str, Any] | None = None
    turn_count: int | None = None
    created_at: datetime
    updated_at: datetime


class ChatSessionDetailResponse(ChatSessionSummaryResponse):
    """Full session detail including ordered chat turns."""

    dept_id: str = ""
    turns: list[ChatTurnResponse] = Field(default_factory=list)


class PaginatedSessionsResponse(BaseModel):
    """Paginated chat session listing."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    items: list[ChatSessionSummaryResponse]
    total: int
    offset: int
    limit: int


class CatalogTableSummaryResponse(BaseModel):
    """Authorized semantic table overview displayed in workbench empty state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_fqn: str
    display_name: str
    description: str
    dialect: str
    datasource_id: str = ""
    row_count_estimate: int | None = None


class CatalogMetricSummaryResponse(BaseModel):
    """Authorized semantic metric overview displayed in workbench empty state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    display_name: str
    description: str
    additivity: Additivity | None = None
    unit: str | None = None


class CatalogSummaryResponse(BaseModel):
    """Authorized catalog summary strictly intersected with UserContext.table_grants."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tables: list[CatalogTableSummaryResponse]
    metrics: list[CatalogMetricSummaryResponse]
    starter_prompts: list[str]


def serialize_chat_turn(turn: StoreChatTurnRecord) -> ChatTurnResponse:
    """Map persisted store ChatTurnRecord into frontend-aligned ChatTurnResponse."""
    return ChatTurnResponse(
        id=turn.id,
        session_id=turn.session_id,
        user_id=turn.user_id,
        turn_index=turn.turn_index,
        trace_id=turn.trace_id,
        question=turn.question,
        requested_mode=turn.requested_mode,
        resolved_mode=turn.resolved_mode,
        status=turn.status,
        summary_text=turn.summary_text,
        report_markdown=turn.report_markdown,
        is_report=turn.is_report,
        report_title=turn.report_title,
        judge_status=turn.judge_status,
        risk_banner=turn.risk_banner,
        sql_events=list(turn.sql_events_json),
        chart_blocks=list(turn.chart_blocks_json),
        provenance=list(turn.provenance_json),
        proposed_preferences=list(turn.proposed_preferences_json),
        active_obj_ids=list(turn.active_obj_ids_json),
        token_usage=dict(turn.token_usage_json),
        latency_ms=turn.latency_ms,
        created_at=turn.created_at,
    )


def _serialize_session_summary(
    session: ChatSessionRecord, *, turn_count: int | None = None
) -> ChatSessionSummaryResponse:
    return ChatSessionSummaryResponse(
        session_id=session.session_id,
        title=session.title,
        last_mode=session.last_mode,
        status=session.status,
        pending_interrupt=session.pending_interrupt_json,
        turn_count=turn_count,
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


def _is_table_authorized(table_fqn: str, user_context: UserContext) -> bool:
    normalized = table_fqn.strip().lower()
    if not normalized:
        return False
    if user_context.get_table_grant(normalized) is not None:
        return True
    parts = normalized.split(".")
    return len(parts) == 2 and user_context.get_table_grant(parts[1]) is not None


@router.get("/sessions", response_model=PaginatedSessionsResponse)
async def list_sessions(
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PaginatedSessionsResponse:
    """List the active user's own chat sessions ordered newest-first."""
    sessions, total = await runtime.store.list_chat_sessions(user.id, limit=limit, offset=offset)
    return PaginatedSessionsResponse(
        items=[_serialize_session_summary(s) for s in sessions],
        total=total,
        offset=offset,
        limit=limit,
    )


@router.get("/sessions/{session_id}", response_model=ChatSessionDetailResponse)
async def get_session(
    session_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> ChatSessionDetailResponse:
    """Return an owned session with its persisted turns."""
    session = await runtime.store.get_chat_session(session_id, user_id=user.id)
    if session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
        )
    turns = await runtime.store.list_session_turns(session.session_id, user_id=user.id)
    return ChatSessionDetailResponse(
        session_id=session.session_id,
        title=session.title,
        last_mode=session.last_mode,
        status=session.status,
        pending_interrupt=session.pending_interrupt_json,
        turn_count=len(turns),
        dept_id=session.dept_id,
        created_at=session.created_at,
        updated_at=session.updated_at,
        turns=[serialize_chat_turn(t) for t in turns],
    )


@router.delete(
    "/sessions/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_session(
    session_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> Response:
    """Delete an owned chat session and its cascaded turns."""
    deleted = await runtime.store.delete_chat_session(session_id, user_id=user.id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SESSION_NOT_FOUND", "message": "Chat session not found."},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/objects/{obj_id}/rows", response_model=ObjectRowsPayload)
async def get_object_rows(
    obj_id: str,
    user: Annotated[UserRecord, Depends(require_active_user)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
    turn_id: str | None = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=5000),
) -> ObjectRowsPayload:
    """Serve paginated dataset rows directly from Parquet; return 410 when expired/missing."""
    del turn_id
    try:
        payload = await runtime.store.read_object_rows(
            obj_id,
            user_id=user.id,
            offset=offset,
            limit=limit,
        )
    except FailClosedError as exc:
        if exc.code == "OBJECT_EXPIRED":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail={
                    "code": "OBJECT_EXPIRED",
                    "message": "数据对象已过期，请重新提问。",
                },
            ) from None
        raise
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "OBJECT_NOT_FOUND", "message": "Data object not found."},
        )
    return payload


@router.get("/catalog/summary", response_model=CatalogSummaryResponse)
async def get_catalog_summary(
    user_context: Annotated[UserContext, Depends(get_current_user_context)],
    runtime: Annotated[WorkbenchRuntime, Depends(get_runtime)],
) -> CatalogSummaryResponse:
    """Return authorized semantic tables, metrics, and grounded starter prompts."""
    if not user_context.table_grants:
        return CatalogSummaryResponse(tables=[], metrics=[], starter_prompts=[])

    tables_out: list[CatalogTableSummaryResponse] = []
    metrics_out: list[CatalogMetricSummaryResponse] = []

    if runtime.semantic_store is not None:
        bundle = await runtime.semantic_store.export_bundle()
        for tbl in sorted(bundle.tables, key=lambda item: item.table_fqn):
            if tbl.status not in {"certified", "draft"}:
                continue
            if not _is_table_authorized(tbl.table_fqn, user_context):
                continue
            tables_out.append(
                CatalogTableSummaryResponse(
                    table_fqn=tbl.table_fqn,
                    display_name=tbl.display_name or tbl.table_fqn,
                    description=tbl.description,
                    dialect=tbl.dialect,
                    datasource_id=tbl.datasource_id,
                    row_count_estimate=tbl.row_count_estimate,
                )
            )
        for metric in sorted(bundle.metrics, key=lambda item: item.name):
            if metric.status not in {"certified", "draft"}:
                continue
            if not any(_is_table_authorized(r.table_fqn, user_context) for r in metric.routes):
                continue
            metrics_out.append(
                CatalogMetricSummaryResponse(
                    name=metric.name,
                    display_name=metric.display_name or metric.name,
                    description=metric.description,
                    additivity=metric.additivity,
                    unit=metric.unit,
                )
            )
    else:
        granted_fqns = sorted(user_context.table_grants.keys())
        summaries, _ = await runtime.store.list_semantic_tables_summary(
            table_fqns=granted_fqns,
            limit=100,
            offset=0,
        )
        for summary in summaries:
            if summary.status not in {"certified", "draft"}:
                continue
            tables_out.append(
                CatalogTableSummaryResponse(
                    table_fqn=summary.table_fqn,
                    display_name=summary.display_name or summary.table_fqn,
                    description=summary.description,
                    dialect=summary.dialect,
                    datasource_id=summary.datasource_id,
                    row_count_estimate=summary.row_count_estimate,
                )
            )

    starter_prompts = _build_starter_prompts(tables_out, metrics_out)
    return CatalogSummaryResponse(
        tables=tables_out,
        metrics=metrics_out,
        starter_prompts=starter_prompts,
    )


def _build_starter_prompts(
    tables: list[CatalogTableSummaryResponse],
    metrics: list[CatalogMetricSummaryResponse],
) -> list[str]:
    prompts: list[str] = []
    if metrics:
        first_metric = metrics[0].display_name or metrics[0].name
        prompts.append(f"查看「{first_metric}」近 7 天的趋势变化")
    if tables:
        first_table = tables[0].display_name or tables[0].table_fqn
        prompts.append(f"按核心维度拆解「{first_table}」近 30 天表现并生成图表")
    if metrics and tables:
        first_metric = metrics[0].display_name or metrics[0].name
        prompts.append(f"对比「{first_metric}」近 7 天与上一周期的变化")
    elif tables:
        first_table = tables[0].display_name or tables[0].table_fqn
        prompts.append(f"分析「{first_table}」近期的异常波动原因并输出图表")
    return prompts[:4]


__all__ = [
    "CatalogMetricSummaryResponse",
    "CatalogSummaryResponse",
    "CatalogTableSummaryResponse",
    "ChatSessionDetailResponse",
    "ChatSessionSummaryResponse",
    "ChatTurnResponse",
    "PaginatedSessionsResponse",
    "router",
    "serialize_chat_turn",
]
