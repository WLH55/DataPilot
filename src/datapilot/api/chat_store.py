"""PostgreSQL 17 (SQLAlchemy 2.0 Core) repository for chat, Parquet objects, and read-only audit."""

from __future__ import annotations

import asyncio
import math
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.auth_store import now_utc, strip_required, validate_pagination
from datapilot.core.contracts import ColumnMeta, DataObjectMeta
from datapilot.core.errors import FailClosedError
from datapilot.data.storage import ParquetStore
from datapilot.db.tables import (
    audit_traces,
    chat_sessions,
    chat_turns,
    data_objects,
    semantic_columns,
    semantic_tables,
    sql_audit_logs,
)
from datapilot.memory.lineage import LineageManager
from datapilot.memory.models import LineageRecord, LineageStatus, ensure_aware_datetime
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord

_UNSET: Any = object()
_OBJ_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")


def serialize_cell(value: Any, *, max_chars: int | None = None) -> tuple[Any, bool]:
    """Convert Arrow/Python cell values into JSON-safe scalars with optional clipping."""
    if value is None or isinstance(value, (bool, int)):
        return value, False
    if isinstance(value, float):
        return (None, False) if (math.isnan(value) or math.isinf(value)) else (value, False)
    if isinstance(value, Decimal):
        num = float(value)
        return (None, False) if (math.isnan(num) or math.isinf(num)) else (num, False)
    if isinstance(value, (datetime, date)):
        text_val = value.isoformat()
    elif isinstance(value, bytes):
        text_val = value.decode("utf-8", errors="replace")
    elif isinstance(value, str):
        text_val = value
    else:
        text_val = str(value)
    if max_chars is None or len(text_val) <= max_chars:
        return text_val, False
    if max_chars <= 3:
        return text_val[:max_chars], True
    return f"{text_val[: max_chars - 3]}...", True


class ChatSessionRecord(BaseModel):
    """Persisted workbench chat session metadata."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    user_id: str
    dept_id: str = ""
    title: str = ""
    last_mode: str = "auto"
    status: str = "active"
    pending_interrupt_json: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class ChatTurnRecord(BaseModel):
    """Persisted chat turn including charts, SQL logs, and active object IDs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    session_id: str
    user_id: str
    turn_index: int = Field(ge=1)
    trace_id: str = ""
    question: str
    requested_mode: str = "auto"
    resolved_mode: str = "fast"
    status: str = "ok"
    summary_text: str = ""
    report_markdown: str = ""
    is_report: bool = False
    report_title: str = ""
    judge_status: str = "skipped"
    risk_banner: str | None = None
    sql_events_json: list[dict[str, Any]] = Field(default_factory=list)
    chart_blocks_json: list[dict[str, Any]] = Field(default_factory=list)
    chart_snapshots_json: dict[str, Any] = Field(default_factory=dict)
    provenance_json: list[dict[str, Any]] = Field(default_factory=list)
    proposed_preferences_json: list[Any] = Field(default_factory=list)
    active_obj_ids_json: list[str] = Field(default_factory=list)
    token_usage_json: dict[str, Any] = Field(default_factory=dict)
    latency_ms: float = 0.0
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class ObjectRowsPayload(BaseModel):
    """Paginated dataset rows served from live Parquet."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    obj_id: str
    columns: list[str]
    rows: list[dict[str, Any]]
    total_rows: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    is_snapshot: bool = False
    snapshot_created_at: datetime | None = None
    truncated: bool = False

    @field_validator("snapshot_created_at")
    @classmethod
    def _norm_opt_ts(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


class SemanticTableAssetSummary(BaseModel):
    """Read-only semantic table asset overview for workbench catalog views."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    datasource_id: str
    dialect: str
    table_fqn: str
    display_name: str = ""
    description: str = ""
    table_role: str = "fact"
    partition_column: str | None = None
    row_count_estimate: int | None = None
    status: str = "draft"
    semantic_version: str = "v1"
    column_count: int = Field(default=0, ge=0)
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


def build_object_rows_from_parquet(
    obj_id: str,
    lineage_rec: LineageRecord,
    parquet_store: ParquetStore | None,
    *,
    offset: int,
    limit: int,
    ref_now: datetime,
) -> ObjectRowsPayload:
    """Slice live Parquet rows for an active DataObject or raise OBJECT_EXPIRED."""
    is_live_eligible = (
        parquet_store is not None
        and lineage_rec.status is LineageStatus.ACTIVE
        and ensure_aware_datetime(lineage_rec.expires_at) > ref_now
    )
    if is_live_eligible and parquet_store is not None:
        try:
            table = parquet_store.read_arrow_table(lineage_rec.meta)
            total_rows = table.num_rows
            columns = list(table.schema.names)
            raw_page = [] if offset >= total_rows else table.slice(offset, limit).to_pylist()
            page_rows = [
                {col: serialize_cell(row.get(col), max_chars=None)[0] for col in columns}
                for row in raw_page
            ]
            return ObjectRowsPayload(
                obj_id=obj_id,
                columns=columns,
                rows=page_rows,
                total_rows=total_rows,
                offset=offset,
                limit=limit,
                is_snapshot=False,
                snapshot_created_at=None,
                truncated=False,
            )
        except FailClosedError as exc:
            if exc.code != "PARQUET_OBJECT_NOT_FOUND":
                raise
    raise FailClosedError("OBJECT_EXPIRED", "数据对象已过期，请重新提问。")


def _row_to_chat_session(row: Mapping[Any, Any]) -> ChatSessionRecord:
    pending = row["pending_interrupt_json"]
    return ChatSessionRecord(
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"]),
        dept_id=str(row["dept_id"] or ""),
        title=str(row["title"] or ""),
        last_mode=str(row["last_mode"] or "auto"),
        status=str(row["status"] or "active"),
        pending_interrupt_json=dict(pending) if isinstance(pending, Mapping) else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_chat_turn(row: Mapping[Any, Any]) -> ChatTurnRecord:
    return ChatTurnRecord(
        id=str(row["id"]),
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"]),
        turn_index=int(row["turn_index"]),
        trace_id=str(row["trace_id"] or ""),
        question=str(row["question"]),
        requested_mode=str(row["requested_mode"] or "auto"),
        resolved_mode=str(row["resolved_mode"] or "fast"),
        status=str(row["status"] or "ok"),
        summary_text=str(row["summary_text"] or ""),
        report_markdown=str(row["report_markdown"] or ""),
        is_report=bool(row["is_report"]),
        report_title=str(row["report_title"] or ""),
        judge_status=str(row["judge_status"] or "skipped"),
        risk_banner=row["risk_banner"],
        sql_events_json=list(row["sql_events_json"] or ()),
        chart_blocks_json=list(row["chart_blocks_json"] or ()),
        chart_snapshots_json=dict(row["chart_snapshots_json"] or {}),
        provenance_json=list(row["provenance_json"] or ()),
        proposed_preferences_json=list(row["proposed_preferences_json"] or ()),
        active_obj_ids_json=[str(x) for x in (row["active_obj_ids_json"] or ())],
        token_usage_json=dict(row["token_usage_json"] or {}),
        latency_ms=float(row["latency_ms"] or 0.0),
        created_at=row["created_at"],
    )


def _row_to_lineage(row: Mapping[Any, Any]) -> LineageRecord:
    cols = tuple(ColumnMeta.model_validate(item) for item in (row["columns_json"] or ()))
    meta = DataObjectMeta(
        obj_id=str(row["obj_id"]),
        source_kind=row["source_kind"],
        upstream_ids=tuple(str(uid) for uid in (row["upstream_ids"] or ())),
        filter_signature=str(row["filter_signature"] or ""),
        parquet_uri=str(row["parquet_uri"]),
        columns=cols,
        row_count=int(row["row_count"]),
        created_at=row["created_at"],
    )
    return LineageRecord(
        meta=meta,
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"] or ""),
        status=LineageStatus(row["status"]),
        stale_reason=row["stale_reason"],
        expires_at=row["expires_at"],
    )


def _row_to_sql_audit(row: Mapping[Any, Any]) -> SqlAuditRecord:
    return SqlAuditRecord(
        id=str(row["id"]),
        trace_id=str(row["trace_id"]),
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"]),
        datasource_id=row["datasource_id"],
        dialect=str(row["dialect"]),
        raw_sql=str(row["raw_sql"]),
        rewritten_sql=row["rewritten_sql"],
        accessed_tables=list(row["accessed_tables"] or ()),
        rls_rewritten=bool(row["rls_rewritten"]),
        decision=row["decision"],
        block_gate=row["block_gate"],
        block_code=row["block_code"],
        error_message=row["error_message"],
        row_count=int(row["row_count"]) if row["row_count"] is not None else None,
        elapsed_ms=float(row["elapsed_ms"]) if row["elapsed_ms"] is not None else None,
        created_at=row["created_at"],
    )


def _row_to_audit_trace(row: Mapping[Any, Any]) -> AuditTraceRecord:
    return AuditTraceRecord(
        trace_id=str(row["trace_id"]),
        session_id=str(row["session_id"]),
        user_id=str(row["user_id"]),
        dept_id=str(row["dept_id"]),
        request_text=str(row["request_text"]),
        mode=str(row["mode"]),
        status=str(row["status"]),
        error_code=row["error_code"],
        total_tokens=int(row["total_tokens"]),
        prompt_tokens=int(row["prompt_tokens"]),
        completion_tokens=int(row["completion_tokens"]),
        latency_ms=float(row["latency_ms"]),
        spans_json=list(row["spans_json"] or ()),
        metadata_json=dict(row["metadata_json"] or {}),
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )


class ChatStore:
    """PostgreSQL-backed store for chat sessions/turns, Parquet objects, and audit reads."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        parquet_store: ParquetStore | None = None,
        lineage_manager: LineageManager | None = None,
    ) -> None:
        self._engine = engine
        self._parquet_store = parquet_store
        self._lineage_manager = lineage_manager

    async def create_chat_session(
        self,
        *,
        user_id: str,
        dept_id: str = "",
        title: str = "",
        last_mode: str = "auto",
        session_id: str | None = None,
        now: datetime | None = None,
    ) -> ChatSessionRecord:
        clean_uid = strip_required(user_id, "user_id")
        sid = (
            session_id.strip() if session_id and session_id.strip() else f"sess_{uuid.uuid4().hex}"
        )
        ref_now = now_utc(now)
        stmt = (
            insert(chat_sessions)
            .values(
                session_id=sid,
                user_id=clean_uid,
                dept_id=dept_id.strip(),
                title=title.strip()[:160],
                last_mode=last_mode.strip() or "auto",
                status="active",
                pending_interrupt_json=None,
                created_at=ref_now,
                updated_at=ref_now,
            )
            .returning(chat_sessions)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_chat_session(row)

    async def get_chat_session(self, session_id: str, *, user_id: str) -> ChatSessionRecord | None:
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        stmt = select(chat_sessions).where(
            chat_sessions.c.session_id == clean_sid,
            chat_sessions.c.user_id == clean_uid,
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_chat_session(row) if row is not None else None

    async def list_chat_sessions(
        self,
        user_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ChatSessionRecord], int]:
        clean_uid = strip_required(user_id, "user_id")
        limit, offset = validate_pagination(limit, offset)
        count_stmt = (
            select(func.count())
            .select_from(chat_sessions)
            .where(chat_sessions.c.user_id == clean_uid)
        )
        data_stmt = (
            select(chat_sessions)
            .where(chat_sessions.c.user_id == clean_uid)
            .order_by(chat_sessions.c.updated_at.desc(), chat_sessions.c.session_id.asc())
            .limit(limit)
            .offset(offset)
        )
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [_row_to_chat_session(r) for r in rows], total

    async def update_chat_session(
        self,
        session_id: str,
        *,
        user_id: str,
        title: str | None = None,
        last_mode: str | None = None,
        status: str | None = None,
        pending_interrupt_json: dict[str, Any] | None = _UNSET,
        now: datetime | None = None,
    ) -> ChatSessionRecord | None:
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        values: dict[str, Any] = {"updated_at": now_utc(now)}
        if title is not None:
            values["title"] = title.strip()[:160]
        if last_mode is not None:
            values["last_mode"] = last_mode.strip()
        if status is not None:
            values["status"] = status.strip()
        if pending_interrupt_json is not _UNSET:
            values["pending_interrupt_json"] = (
                dict(pending_interrupt_json) if pending_interrupt_json is not None else None
            )
        stmt = (
            update(chat_sessions)
            .where(
                chat_sessions.c.session_id == clean_sid,
                chat_sessions.c.user_id == clean_uid,
            )
            .values(**values)
            .returning(chat_sessions)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_chat_session(row) if row is not None else None

    async def delete_chat_session(self, session_id: str, *, user_id: str) -> bool:
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        stmt = delete(chat_sessions).where(
            chat_sessions.c.session_id == clean_sid,
            chat_sessions.c.user_id == clean_uid,
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0) > 0

    async def save_chat_turn(
        self,
        *,
        session_id: str,
        user_id: str,
        question: str,
        trace_id: str = "",
        requested_mode: str = "standard",
        resolved_mode: str = "standard",
        status: str = "ok",
        summary_text: str = "",
        report_markdown: str = "",
        is_report: bool | None = None,
        report_title: str = "",
        sql_events: Sequence[Mapping[str, Any]] = (),
        chart_blocks: Sequence[Mapping[str, Any]] = (),
        active_obj_ids: Sequence[str] = (),
        token_usage: Mapping[str, Any] | None = None,
        latency_ms: float = 0.0,
        turn_id: str | None = None,
        now: datetime | None = None,
    ) -> ChatTurnRecord:
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        clean_question = strip_required(question, "question")
        ref_now = now_utc(now)
        tid = turn_id.strip() if turn_id and turn_id.strip() else f"turn_{uuid.uuid4().hex}"
        sql_events_list = [dict(item) for item in sql_events]
        chart_blocks_list = [dict(item) for item in chart_blocks]
        effective_is_report = bool(chart_blocks_list) if is_report is None else bool(is_report)
        effective_title = report_title.strip()[:120]
        if effective_is_report and not effective_title:
            effective_title = clean_question[:80]
        effective_summary = summary_text.strip() or report_markdown.strip()[:240]

        async with self._engine.begin() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(chat_sessions)
                        .where(
                            chat_sessions.c.session_id == clean_sid,
                            chat_sessions.c.user_id == clean_uid,
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .one_or_none()
            )
            if sess_row is None:
                raise FailClosedError(
                    "SESSION_OWNERSHIP_VIOLATION",
                    f"Chat session '{clean_sid}' does not exist or is not owned by user.",
                )
            max_idx = (
                await conn.execute(
                    select(func.max(chat_turns.c.turn_index)).where(
                        chat_turns.c.session_id == clean_sid
                    )
                )
            ).scalar_one_or_none()
            next_index = int(max_idx or 0) + 1
            turn_row = (
                (
                    await conn.execute(
                        insert(chat_turns)
                        .values(
                            id=tid,
                            session_id=clean_sid,
                            user_id=clean_uid,
                            turn_index=next_index,
                            trace_id=trace_id.strip(),
                            question=clean_question,
                            requested_mode=requested_mode.strip() or "standard",
                            resolved_mode=resolved_mode.strip() or "standard",
                            status=status.strip() or "ok",
                            summary_text=effective_summary,
                            report_markdown=report_markdown,
                            is_report=effective_is_report,
                            report_title=effective_title,
                            judge_status="skipped",
                            risk_banner=None,
                            sql_events_json=sql_events_list,
                            chart_blocks_json=chart_blocks_list,
                            chart_snapshots_json={},
                            provenance_json=[],
                            proposed_preferences_json=[],
                            active_obj_ids_json=[str(x) for x in active_obj_ids],
                            token_usage_json=dict(token_usage) if token_usage else {},
                            latency_ms=float(latency_ms),
                            created_at=ref_now,
                        )
                        .returning(chat_turns)
                    )
                )
                .mappings()
                .one()
            )
            new_title = str(sess_row["title"] or "").strip() or clean_question[:80]
            await conn.execute(
                update(chat_sessions)
                .where(chat_sessions.c.session_id == clean_sid)
                .values(
                    title=new_title,
                    last_mode=requested_mode.strip() or str(sess_row["last_mode"] or "standard"),
                    status="active",
                    pending_interrupt_json=None,
                    updated_at=ref_now,
                )
            )
        return _row_to_chat_turn(turn_row)

    async def list_session_turns(self, session_id: str, *, user_id: str) -> list[ChatTurnRecord]:
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        stmt = (
            select(chat_turns)
            .where(chat_turns.c.session_id == clean_sid, chat_turns.c.user_id == clean_uid)
            .order_by(chat_turns.c.turn_index.asc(), chat_turns.c.created_at.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_chat_turn(r) for r in rows]

    async def register_data_object(
        self,
        meta: DataObjectMeta,
        *,
        session_id: str,
        user_id: str,
        expires_at: datetime,
        status: LineageStatus = LineageStatus.ACTIVE,
        stale_reason: str | None = None,
    ) -> LineageRecord:
        """Persist a DataObject lineage entry for live Parquet resolution."""
        clean_sid = strip_required(session_id, "session_id")
        clean_uid = strip_required(user_id, "user_id")
        values: dict[str, Any] = {
            "obj_id": meta.obj_id,
            "session_id": clean_sid,
            "user_id": clean_uid,
            "source_kind": meta.source_kind,
            "upstream_ids": list(meta.upstream_ids),
            "filter_signature": meta.filter_signature,
            "parquet_uri": meta.parquet_uri,
            "columns_json": [col.model_dump(mode="json") for col in meta.columns],
            "row_count": meta.row_count,
            "status": status.value,
            "stale_reason": stale_reason,
            "created_at": ensure_aware_datetime(meta.created_at),
            "expires_at": ensure_aware_datetime(expires_at),
        }
        stmt = (
            pg_insert(data_objects)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[data_objects.c.obj_id],
                set_={k: v for k, v in values.items() if k != "obj_id"},
            )
            .returning(data_objects)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_lineage(row)

    async def read_object_rows(
        self,
        obj_id: str,
        *,
        user_id: str,
        offset: int = 0,
        limit: int = 500,
        now: datetime | None = None,
    ) -> ObjectRowsPayload | None:
        """Read rows directly from live Parquet; raise OBJECT_EXPIRED if expired or missing."""
        clean_uid = strip_required(user_id, "user_id")
        clean_obj = obj_id.strip()
        if not _OBJ_ID_RE.fullmatch(clean_obj):
            return None
        limit, offset = validate_pagination(limit, offset)
        ref_now = now_utc(now)

        stmt = select(data_objects).where(data_objects.c.obj_id == clean_obj)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            return None
        lineage_rec = _row_to_lineage(row)
        if lineage_rec.user_id:
            if lineage_rec.user_id != clean_uid:
                return None
        elif await self.get_chat_session(lineage_rec.session_id, user_id=clean_uid) is None:
            return None
        return await asyncio.to_thread(
            build_object_rows_from_parquet,
            clean_obj,
            lineage_rec,
            self._parquet_store,
            offset=offset,
            limit=limit,
            ref_now=ref_now,
        )

    async def list_sql_audit_logs(
        self,
        *,
        user_id: str | None = None,
        decision: Literal["allowed", "blocked", "error"] | None = None,
        trace_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SqlAuditRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        conditions: list[Any] = []
        if user_id and user_id.strip():
            conditions.append(sql_audit_logs.c.user_id == user_id.strip())
        if decision:
            conditions.append(sql_audit_logs.c.decision == decision)
        if trace_id and trace_id.strip():
            conditions.append(sql_audit_logs.c.trace_id == trace_id.strip())
        count_stmt = select(func.count()).select_from(sql_audit_logs)
        data_stmt = (
            select(sql_audit_logs)
            .order_by(sql_audit_logs.c.created_at.desc(), sql_audit_logs.c.id.asc())
            .limit(limit)
            .offset(offset)
        )
        if conditions:
            cond = and_(*conditions)
            count_stmt = count_stmt.where(cond)
            data_stmt = data_stmt.where(cond)
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [_row_to_sql_audit(r) for r in rows], total

    async def list_audit_traces(
        self,
        *,
        user_id: str | None = None,
        mode: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AuditTraceRecord], int]:
        limit, offset = validate_pagination(limit, offset)
        conditions: list[Any] = []
        if user_id and user_id.strip():
            conditions.append(audit_traces.c.user_id == user_id.strip())
        if mode and mode.strip():
            conditions.append(audit_traces.c.mode == mode.strip())
        if status and status.strip():
            conditions.append(audit_traces.c.status == status.strip())
        count_stmt = select(func.count()).select_from(audit_traces)
        data_stmt = (
            select(audit_traces)
            .order_by(audit_traces.c.started_at.desc(), audit_traces.c.trace_id.asc())
            .limit(limit)
            .offset(offset)
        )
        if conditions:
            cond = and_(*conditions)
            count_stmt = count_stmt.where(cond)
            data_stmt = data_stmt.where(cond)
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [_row_to_audit_trace(r) for r in rows], total

    async def list_semantic_tables_summary(
        self,
        *,
        datasource_id: str | None = None,
        status: str | None = None,
        table_fqns: Collection[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SemanticTableAssetSummary], int]:
        limit, offset = validate_pagination(limit, offset)
        fqn_set = (
            {f.strip().lower() for f in table_fqns if f.strip()} if table_fqns is not None else None
        )
        if fqn_set is not None and not fqn_set:
            return [], 0
        conditions: list[Any] = []
        if datasource_id and datasource_id.strip():
            conditions.append(semantic_tables.c.datasource_id == datasource_id.strip())
        if status and status.strip():
            conditions.append(semantic_tables.c.status == status.strip())
        if fqn_set is not None:
            conditions.append(func.lower(semantic_tables.c.table_fqn).in_(sorted(fqn_set)))
        col_counts = (
            select(
                semantic_columns.c.table_id,
                func.count(semantic_columns.c.id).label("column_count"),
            )
            .group_by(semantic_columns.c.table_id)
            .subquery()
        )
        count_stmt = select(func.count()).select_from(semantic_tables)
        data_stmt = (
            select(
                semantic_tables.c.id,
                semantic_tables.c.datasource_id,
                semantic_tables.c.dialect,
                semantic_tables.c.table_fqn,
                semantic_tables.c.display_name,
                semantic_tables.c.description,
                semantic_tables.c.table_role,
                semantic_tables.c.partition_column,
                semantic_tables.c.row_count_estimate,
                semantic_tables.c.status,
                semantic_tables.c.semantic_version,
                semantic_tables.c.updated_at,
                func.coalesce(col_counts.c.column_count, 0).label("column_count"),
            )
            .outerjoin(col_counts, semantic_tables.c.id == col_counts.c.table_id)
            .order_by(semantic_tables.c.table_fqn.asc(), semantic_tables.c.id.asc())
            .limit(limit)
            .offset(offset)
        )
        if conditions:
            cond = and_(*conditions)
            count_stmt = count_stmt.where(cond)
            data_stmt = data_stmt.where(cond)
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [
            SemanticTableAssetSummary(
                id=str(row["id"]),
                datasource_id=str(row["datasource_id"]),
                dialect=str(row["dialect"]),
                table_fqn=str(row["table_fqn"]),
                display_name=str(row["display_name"] or ""),
                description=str(row["description"] or ""),
                table_role=str(row["table_role"] or "fact"),
                partition_column=row["partition_column"],
                row_count_estimate=(
                    int(row["row_count_estimate"])
                    if row["row_count_estimate"] is not None
                    else None
                ),
                status=str(row["status"] or "draft"),
                semantic_version=str(row["semantic_version"] or "v1"),
                column_count=int(row["column_count"] or 0),
                updated_at=row["updated_at"],
            )
            for row in rows
        ], total


__all__ = [
    "ChatSessionRecord",
    "ChatStore",
    "ChatTurnRecord",
    "ObjectRowsPayload",
    "SemanticTableAssetSummary",
    "build_object_rows_from_parquet",
    "serialize_cell",
]
