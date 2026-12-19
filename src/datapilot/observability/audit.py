"""Audit trace and SQL compliance ledger backed by SQLAlchemy 2.0 Core."""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.db.tables import audit_traces, sql_audit_logs

type SqlDecision = Literal["allowed", "blocked", "error"]


def _strip_required(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


def _ensure_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class AuditTraceRecord(BaseModel):
    """Immutable request-level audit summary matching datapilot.db.tables.audit_traces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: str
    session_id: str = ""
    user_id: str = ""
    dept_id: str = ""
    request_text: str = ""
    mode: str = "fast"
    status: str = "ok"
    error_code: str | None = None
    total_tokens: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    latency_ms: float = Field(default=0.0, ge=0.0)
    spans_json: list[dict[str, Any]] = Field(default_factory=list)
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    @field_validator("trace_id", "mode", "status")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _strip_required(value, str(info.field_name))

    @field_validator("started_at")
    @classmethod
    def _normalize_started_at(cls, value: datetime) -> datetime:
        return _ensure_utc(value)

    @field_validator("finished_at")
    @classmethod
    def _normalize_finished_at(cls, value: datetime | None) -> datetime | None:
        return _ensure_utc(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_timestamps(self) -> AuditTraceRecord:
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("finished_at cannot be earlier than started_at.")
        return self


class SqlAuditRecord(BaseModel):
    """Immutable per-SQL guardrail/execution audit entry matching sql_audit_logs."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str
    session_id: str = ""
    user_id: str = ""
    datasource_id: str | None = None
    dialect: str = ""
    raw_sql: str
    rewritten_sql: str | None = None
    accessed_tables: list[str] = Field(default_factory=list)
    rls_rewritten: bool = False
    decision: SqlDecision
    block_gate: str | None = None
    block_code: str | None = None
    error_message: str | None = None
    row_count: int | None = Field(default=None, ge=0)
    elapsed_ms: float | None = Field(default=None, ge=0.0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("decision", mode="before")
    @classmethod
    def _normalize_decision(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("dialect")
    @classmethod
    def _normalize_dialect(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("id", "trace_id", "raw_sql")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _strip_required(value, str(info.field_name))

    @field_validator("created_at")
    @classmethod
    def _normalize_created_at(cls, value: datetime) -> datetime:
        return _ensure_utc(value)

    @model_validator(mode="after")
    def _validate_decision_fields(self) -> SqlAuditRecord:
        if self.decision == "blocked" and not (
            (self.block_gate and self.block_gate.strip())
            or (self.block_code and self.block_code.strip())
        ):
            raise ValueError("Blocked SQL audit record must specify block_gate or block_code.")
        return self


def _row_to_trace(row: Mapping[Any, Any]) -> AuditTraceRecord:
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


def _row_to_sql_log(row: Mapping[Any, Any]) -> SqlAuditRecord:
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


class AuditStore:
    """Async SQLAlchemy Core store (with optional in-memory mode) for audit traces and SQL logs."""

    def __init__(self, engine: AsyncEngine | None = None) -> None:
        self._engine = engine
        self._traces: dict[str, AuditTraceRecord] = {}
        self._sql_logs: dict[str, list[SqlAuditRecord]] = {}
        self._sql_log_ids: set[str] = set()

    async def save_trace(self, record: AuditTraceRecord) -> AuditTraceRecord:
        """Insert or update a request-level audit trace keyed by trace_id."""
        if self._engine is None:
            self._traces[record.trace_id] = record
            return record
        values: dict[str, Any] = {
            "trace_id": record.trace_id,
            "session_id": record.session_id,
            "user_id": record.user_id,
            "dept_id": record.dept_id,
            "request_text": record.request_text,
            "mode": record.mode,
            "status": record.status,
            "error_code": record.error_code,
            "total_tokens": record.total_tokens,
            "prompt_tokens": record.prompt_tokens,
            "completion_tokens": record.completion_tokens,
            "latency_ms": record.latency_ms,
            "spans_json": list(record.spans_json),
            "metadata_json": dict(record.metadata_json),
            "started_at": record.started_at,
            "finished_at": record.finished_at,
        }
        update_values = {key: val for key, val in values.items() if key != "trace_id"}
        stmt = (
            pg_insert(audit_traces)
            .values(**values)
            .on_conflict_do_update(
                index_elements=[audit_traces.c.trace_id],
                set_=update_values,
            )
        )
        async with self._engine.begin() as conn:
            await conn.execute(stmt)
        return record

    async def save_sql_log(self, record: SqlAuditRecord) -> SqlAuditRecord:
        """Append a guarded or blocked SQL execution audit log linked by trace_id."""
        if self._engine is None:
            if record.id in self._sql_log_ids:
                raise ValueError(f"Duplicate sql_audit_logs id: {record.id}")
            self._sql_log_ids.add(record.id)
            self._sql_logs.setdefault(record.trace_id, []).append(record)
            return record
        values: dict[str, Any] = {
            "id": record.id,
            "trace_id": record.trace_id,
            "session_id": record.session_id,
            "user_id": record.user_id,
            "datasource_id": record.datasource_id,
            "dialect": record.dialect,
            "raw_sql": record.raw_sql,
            "rewritten_sql": record.rewritten_sql,
            "accessed_tables": list(record.accessed_tables),
            "rls_rewritten": record.rls_rewritten,
            "decision": record.decision,
            "block_gate": record.block_gate,
            "block_code": record.block_code,
            "error_message": record.error_message,
            "row_count": record.row_count,
            "elapsed_ms": record.elapsed_ms,
            "created_at": record.created_at,
        }
        stmt = insert(sql_audit_logs).values(**values)
        async with self._engine.begin() as conn:
            await conn.execute(stmt)
        return record

    async def get_trace(self, trace_id: str) -> AuditTraceRecord | None:
        """Retrieve a single audit trace by trace_id."""
        cleaned = _strip_required(trace_id, "trace_id")
        if self._engine is None:
            return self._traces.get(cleaned)
        stmt = select(audit_traces).where(audit_traces.c.trace_id == cleaned)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_trace(row) if row is not None else None

    async def list_sql_logs(self, trace_id: str) -> list[SqlAuditRecord]:
        """List all SQL audit entries linked to trace_id in chronological order."""
        cleaned = _strip_required(trace_id, "trace_id")
        if self._engine is None:
            entries = self._sql_logs.get(cleaned, ())
            return sorted(entries, key=lambda item: (item.created_at, item.id))
        stmt = (
            select(sql_audit_logs)
            .where(sql_audit_logs.c.trace_id == cleaned)
            .order_by(sql_audit_logs.c.created_at.asc(), sql_audit_logs.c.id.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_sql_log(row) for row in rows]


__all__ = [
    "AuditStore",
    "AuditTraceRecord",
    "SqlAuditRecord",
    "SqlDecision",
]
