"""Async SQLAlchemy 2.0 Core (+ in-memory) workbench, auth, RBAC, snapshot, and audit store."""

from __future__ import annotations

import asyncio
import math
import re
import secrets
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, delete, func, insert, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.api.auth import (
    generate_session_token,
    hash_session_token,
    normalize_email,
)
from datapilot.api.rbac import (
    DepartmentMemberRole,
    DepartmentTableGrantRecord,
    RlsScopeInput,
    RoleRecord,
    RoleTableGrantRecord,
    UserRecord,
    UserRlsScopeRecord,
    UserStatus,
    resolve_user_context,
)
from datapilot.core.contracts import ColumnMeta, DataObjectMeta
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.core.security import RowFilter, UserContext
from datapilot.data.post_gates import verify_answer_numbers
from datapilot.data.storage import ParquetStore
from datapilot.db.tables import (
    audit_traces,
    chat_sessions,
    chat_turns,
    data_objects,
    datasources,
    department_invitations,
    department_members,
    department_table_grants,
    departments,
    role_table_grants,
    roles,
    semantic_columns,
    semantic_tables,
    sql_audit_logs,
    user_rls_scopes,
    user_roles,
    user_sessions,
    users,
)
from datapilot.memory.lineage import LineageManager
from datapilot.memory.models import LineageRecord, LineageStatus, ensure_aware_datetime
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord

_UNSET: Any = object()
_LOGGER = structlog.get_logger(__name__)
_SETUP_ADVISORY_LOCK_KEY = 782_349_102_341
_DEPT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_OBJ_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")
_SOURCE_COL_SPLIT_RE = re.compile(r"[\[\.\*/%]")
_MARKDOWN_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$", re.MULTILINE)


def _now_utc(now: datetime | None = None) -> datetime:
    return ensure_aware_datetime(now) if now is not None else datetime.now(UTC)


def _strip_required(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    return cleaned


def _clip_str(value: str, max_chars: int) -> tuple[str, bool]:
    if len(value) <= max_chars:
        return value, False
    if max_chars <= 3:
        return value[:max_chars], True
    return f"{value[: max_chars - 3]}...", True


def _serialize_cell(value: Any, *, max_chars: int | None) -> tuple[Any, bool]:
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
    if max_chars is None:
        return text_val, False
    return _clip_str(text_val, max_chars)


def _parse_provenance_source(source: str) -> tuple[str, str]:
    if "." not in source:
        return source, ""
    obj_id, rest = source.split(".", 1)
    column = _SOURCE_COL_SPLIT_RE.split(rest, maxsplit=1)[0]
    return obj_id, column


def _derive_report_title(
    report_title: str,
    report_markdown: str,
    chart_blocks: Sequence[Mapping[str, Any]],
    question: str,
) -> str:
    if report_title.strip():
        return report_title.strip()[:120]
    match = _MARKDOWN_HEADING_RE.search(report_markdown)
    if match:
        return match.group(1).strip()[:120]
    for block in chart_blocks:
        spec = block.get("spec")
        if isinstance(spec, Mapping):
            title = str(spec.get("title") or "").strip()
            if title:
                return title[:120]
    return question.strip()[:80]


def _validate_pagination(limit: int, offset: int, *, max_limit: int = 5000) -> tuple[int, int]:
    if offset < 0:
        raise ValueError("offset must be >= 0.")
    if limit < 1 or limit > max_limit:
        raise ValueError(f"limit must be between 1 and {max_limit}.")
    return limit, offset


def _check_unique_scopes(scopes: Sequence[RlsScopeInput]) -> None:
    seen: set[tuple[str, str]] = set()
    for scope in scopes:
        key = (scope.table_fqn, scope.column_name)
        if key in seen:
            raise RecoverableToolError(
                "DUPLICATE_RLS_SCOPE",
                f"Duplicate RLS scope for table '{scope.table_fqn}', column '{scope.column_name}'.",
            )
        seen.add(key)


class UserSessionRecord(BaseModel):
    """Persisted opaque session metadata (stores SHA-256 hash only)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token_hash: str
    user_id: str
    expires_at: datetime
    revoked_at: datetime | None = None
    last_seen_at: datetime
    user_agent: str = ""
    ip_addr: str = ""
    created_at: datetime

    @field_validator("expires_at", "last_seen_at", "created_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)

    @field_validator("revoked_at")
    @classmethod
    def _norm_opt_ts(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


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


class ProvenanceEntry(BaseModel):
    """Compact 0-Token grounded number citation stored on a completed turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token: str
    value: float
    source: str
    obj_id: str
    column: str


class ChatTurnRecord(BaseModel):
    """Persisted chat turn including charts, SQL logs, provenance, and frozen snapshots."""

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


class ReportSummaryRecord(BaseModel):
    """Compact saved-report summary for the My Reports sidebar tab."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    turn_id: str
    session_id: str
    report_title: str
    question: str
    summary_text: str
    resolved_mode: str
    judge_status: str
    has_risk_banner: bool
    risk_banner: str | None = None
    chart_count: int = Field(ge=0)
    has_snapshot: bool = False
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class ObjectRowsPayload(BaseModel):
    """Paginated dataset rows served from live Parquet or frozen report snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    obj_id: str
    columns: list[str]
    rows: list[dict[str, Any]]
    total_rows: int = Field(ge=0)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1)
    is_snapshot: bool
    snapshot_created_at: datetime | None = None
    truncated: bool = False

    @field_validator("snapshot_created_at")
    @classmethod
    def _norm_opt_ts(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


class RoleWithGrants(BaseModel):
    """RBAC role bundled with its table/column/PII grants."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    role: RoleRecord
    table_grants: tuple[RoleTableGrantRecord, ...] = ()


class DatasourceAssetSummary(BaseModel):
    """Read-only datasource summary strictly excluding encrypted or plaintext credentials."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    dialect: str
    host: str
    port: int
    username: str
    database: str
    connect_timeout_sec: int = 10
    query_timeout_sec: int = 30
    max_partitions: int = 90
    max_full_scan_rows: int = 500000
    is_active: bool = True
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class SemanticTableAssetSummary(BaseModel):
    """Read-only semantic table asset overview for admin and workbench catalog views."""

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


class DemoAccountHint(BaseModel):
    """Non-secret dev/test quick-fill demo account descriptor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    email: str
    display_name: str
    role_label: str
    scope_summary: str
    password_hint: str


class DepartmentRecord(BaseModel):
    """Persisted first-class department record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    dept_key: str
    display_name: str
    description: str = ""
    created_by: str = ""
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class DepartmentMembershipSummary(BaseModel):
    """Authenticated user's membership in a department."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dept_id: str
    dept_key: str
    display_name: str
    description: str = ""
    member_role: DepartmentMemberRole
    joined_at: datetime

    @field_validator("joined_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class DepartmentMemberDetail(BaseModel):
    """Department member row returned to department/platform administrators."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dept_id: str
    user_id: str
    email: str
    display_name: str
    is_admin: bool
    status: UserStatus
    member_role: DepartmentMemberRole
    joined_at: datetime
    role_ids: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)

    @field_validator("joined_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class DepartmentInvitationRecord(BaseModel):
    """Opaque invitation link/code allowing colleagues to join a department."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    dept_id: str
    code: str
    created_by: str = ""
    max_uses: int | None = None
    used_count: int = 0
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def _norm_ts(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)

    @field_validator("expires_at", "revoked_at")
    @classmethod
    def _norm_opt_ts(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


def extract_number_provenance(
    answer_text: str,
    objects: Sequence[DataObjectMeta],
    parquet_store: ParquetStore,
    *,
    abs_tol: float = 0.02,
    rel_tol: float = 0.005,
) -> list[ProvenanceEntry]:
    """Compute deduplicated 0-Token numeric provenance entries from answer prose and Parquet."""
    if not answer_text.strip() or not objects:
        return []
    readable_objects: list[DataObjectMeta] = []
    for meta in objects:
        try:
            parquet_store.read_arrow_table(meta)
        except FailClosedError as exc:
            if exc.code == "PARQUET_OBJECT_NOT_FOUND":
                continue
            raise
        readable_objects.append(meta)
    if not readable_objects:
        return []

    report = verify_answer_numbers(
        answer_text,
        readable_objects,
        parquet_store,
        abs_tol=abs_tol,
        rel_tol=rel_tol,
    )
    entries: list[ProvenanceEntry] = []
    seen: set[tuple[str, str, str]] = set()
    for item in report.matched:
        obj_id, column = _parse_provenance_source(item.source)
        dedupe_key = (item.raw_token, obj_id, column)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        entries.append(
            ProvenanceEntry(
                token=item.raw_token,
                value=item.value,
                source=item.source,
                obj_id=obj_id,
                column=column,
            )
        )
    return entries


def _row_to_user(row: Mapping[Any, Any]) -> UserRecord:
    return UserRecord(
        id=str(row["id"]),
        email=str(row["email"]),
        display_name=str(row["display_name"]),
        dept_id=str(row["dept_id"] or ""),
        requested_dept=str(row["requested_dept"] or ""),
        apply_reason=str(row["apply_reason"] or ""),
        is_admin=bool(row["is_admin"]),
        status=row["status"],
        approved_by=row["approved_by"],
        approved_at=row["approved_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_session(row: Mapping[Any, Any]) -> UserSessionRecord:
    return UserSessionRecord(
        token_hash=str(row["token_hash"]),
        user_id=str(row["user_id"]),
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        last_seen_at=row["last_seen_at"],
        user_agent=str(row["user_agent"] or ""),
        ip_addr=str(row["ip_addr"] or ""),
        created_at=row["created_at"],
    )


def _row_to_role(row: Mapping[Any, Any]) -> RoleRecord:
    raw_dept = row.get("dept_id")
    dept_id = str(raw_dept).strip() if raw_dept is not None and str(raw_dept).strip() else None
    return RoleRecord(
        id=str(row["id"]),
        role_key=str(row["role_key"]),
        display_name=str(row["display_name"]),
        description=str(row["description"] or ""),
        dept_id=dept_id,
        is_system=bool(row["is_system"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_department(row: Mapping[Any, Any]) -> DepartmentRecord:
    return DepartmentRecord(
        id=str(row["id"]),
        dept_key=str(row["dept_key"]),
        display_name=str(row["display_name"]),
        description=str(row["description"] or ""),
        created_by=str(row["created_by"] or ""),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_invitation(row: Mapping[Any, Any]) -> DepartmentInvitationRecord:
    return DepartmentInvitationRecord(
        id=str(row["id"]),
        dept_id=str(row["dept_id"]),
        code=str(row["code"]),
        created_by=str(row["created_by"] or ""),
        max_uses=int(row["max_uses"]) if row["max_uses"] is not None else None,
        used_count=int(row["used_count"] or 0),
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        created_at=row["created_at"],
    )


def _row_to_dept_table_grant(row: Mapping[Any, Any]) -> DepartmentTableGrantRecord:
    return DepartmentTableGrantRecord(
        id=str(row["id"]),
        dept_id=str(row["dept_id"]),
        table_fqn=str(row["table_fqn"]),
        allowed_columns=tuple(str(c) for c in (row["allowed_columns"] or ())),
        pii_columns=tuple(str(c) for c in (row["pii_columns"] or ())),
        allow_all_columns=bool(row["allow_all_columns"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_role_grant(row: Mapping[Any, Any]) -> RoleTableGrantRecord:
    raw_fixed = row["fixed_row_filters"] or ()
    fixed = tuple(RowFilter.model_validate(item) for item in raw_fixed)
    return RoleTableGrantRecord(
        id=str(row["id"]),
        role_id=str(row["role_id"]),
        table_fqn=str(row["table_fqn"]),
        allowed_columns=tuple(str(c) for c in (row["allowed_columns"] or ())),
        pii_columns=tuple(str(c) for c in (row["pii_columns"] or ())),
        required_rls_columns=tuple(str(c) for c in (row["required_rls_columns"] or ())),
        fixed_row_filters=fixed,
        allow_all_rows=bool(row["allow_all_rows"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_rls_scope(row: Mapping[Any, Any]) -> UserRlsScopeRecord:
    return UserRlsScopeRecord(
        id=str(row["id"]),
        user_id=str(row["user_id"]),
        table_fqn=str(row["table_fqn"]),
        column_name=str(row["column_name"]),
        op=row["op"],
        values=tuple(row["values_json"] or ()),
        allow_all_rows=bool(row["allow_all_rows"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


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


def _turn_to_report_summary(turn: ChatTurnRecord) -> ReportSummaryRecord:
    return ReportSummaryRecord(
        turn_id=turn.id,
        session_id=turn.session_id,
        report_title=turn.report_title or turn.question[:80],
        question=turn.question,
        summary_text=turn.summary_text,
        resolved_mode=turn.resolved_mode,
        judge_status=turn.judge_status,
        has_risk_banner=turn.risk_banner is not None,
        risk_banner=turn.risk_banner,
        chart_count=len(turn.chart_blocks_json),
        has_snapshot=bool(turn.chart_snapshots_json),
        created_at=turn.created_at,
    )


def _row_to_report_summary(row: Mapping[Any, Any]) -> ReportSummaryRecord:
    question = str(row["question"])
    report_title = str(row["report_title"] or "").strip() or question[:80]
    risk_banner = row["risk_banner"]
    return ReportSummaryRecord(
        turn_id=str(row["id"]),
        session_id=str(row["session_id"]),
        report_title=report_title,
        question=question,
        summary_text=str(row["summary_text"] or ""),
        resolved_mode=str(row["resolved_mode"] or "fast"),
        judge_status=str(row["judge_status"] or "skipped"),
        has_risk_banner=risk_banner is not None,
        risk_banner=risk_banner,
        chart_count=int(row["chart_count"] or 0),
        has_snapshot=bool(row["has_snapshot"]),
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


def _row_to_datasource_summary(row: Mapping[Any, Any]) -> DatasourceAssetSummary:
    return DatasourceAssetSummary(
        id=str(row["id"]),
        name=str(row["name"]),
        dialect=str(row["dialect"]),
        host=str(row["host"]),
        port=int(row["port"]),
        username=str(row["username"]),
        database=str(row["database"]),
        connect_timeout_sec=int(row["connect_timeout_sec"]),
        query_timeout_sec=int(row["query_timeout_sec"]),
        max_partitions=int(row["max_partitions"]),
        max_full_scan_rows=int(row["max_full_scan_rows"]),
        is_active=bool(row["is_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class WorkbenchStore:
    """PostgreSQL 17 (SQLAlchemy 2.0 Core) + in-memory repository for auth, RBAC, and workbench."""

    def __init__(
        self,
        engine: AsyncEngine | None = None,
        *,
        parquet_store: ParquetStore | None = None,
        lineage_manager: LineageManager | None = None,
        max_snapshot_rows: int = 2000,
        max_snapshot_cell_chars: int = 200,
    ) -> None:
        if max_snapshot_rows < 1:
            raise ValueError("max_snapshot_rows must be >= 1.")
        if max_snapshot_cell_chars < 1:
            raise ValueError("max_snapshot_cell_chars must be >= 1.")
        self._engine = engine
        self._parquet_store = parquet_store
        self._lineage_manager = lineage_manager
        self._max_snapshot_rows = max_snapshot_rows
        self._max_snapshot_cell_chars = max_snapshot_cell_chars

        # In-memory backing stores used when engine is None.
        self._users: dict[str, UserRecord] = {}
        self._user_passwords: dict[str, str] = {}
        self._user_id_by_email: dict[str, str] = {}
        self._sessions: dict[str, UserSessionRecord] = {}
        self._roles: dict[str, RoleRecord] = {}
        self._role_id_by_key: dict[str, str] = {}
        self._role_grants: dict[str, list[RoleTableGrantRecord]] = {}
        self._user_roles: dict[str, list[str]] = {}
        self._user_scopes: dict[str, list[UserRlsScopeRecord]] = {}
        self._chat_sessions: dict[str, ChatSessionRecord] = {}
        self._chat_turns: dict[str, ChatTurnRecord] = {}
        self._data_objects: dict[str, LineageRecord] = {}
        self._sql_audit_logs: list[SqlAuditRecord] = []
        self._audit_traces: list[AuditTraceRecord] = []
        self._datasources: list[DatasourceAssetSummary] = []
        self._semantic_tables: list[SemanticTableAssetSummary] = []
        self._departments: dict[str, DepartmentRecord] = {}
        self._department_id_by_key: dict[str, str] = {}
        self._department_members: dict[tuple[str, str], tuple[DepartmentMemberRole, datetime]] = {}
        self._department_invitations: dict[str, DepartmentInvitationRecord] = {}
        self._department_table_grants: dict[str, list[DepartmentTableGrantRecord]] = {}
        self._mem_setup_lock = asyncio.Lock()

    @property
    def engine(self) -> AsyncEngine | None:
        """Expose the optional async SQLAlchemy engine for sibling read-only queries."""
        return self._engine

    # ------------------------------------------------------------------
    # Users & Admin Approval
    # ------------------------------------------------------------------

    async def has_any_users(self) -> bool:
        """Return True once at least one user exists in the store."""
        if self._engine is None:
            return bool(self._users)
        async with self._engine.connect() as conn:
            found = (await conn.execute(select(users.c.id).limit(1))).scalar_one_or_none()
        return found is not None

    async def setup_first_admin(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        initial_department_name: str = "",
        admin_role_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[UserRecord, DepartmentRecord | None]:
        """Atomically create the initial super-admin only when zero users exist."""
        clean_email = normalize_email(email)
        clean_name = _strip_required(display_name, "display_name")
        clean_hash = _strip_required(password_hash, "password_hash")
        clean_dept_name = initial_department_name.strip()
        ref_now = _now_utc(now)
        uid = str(uuid.uuid4())

        if self._engine is None:
            async with self._mem_setup_lock:
                if self._users:
                    raise FailClosedError(
                        "SETUP_ALREADY_COMPLETED",
                        "Initial administrator setup has already been completed.",
                    )
                dept_rec: DepartmentRecord | None = None
                dept_id_val = ""
                if clean_dept_name:
                    dept_id_val = self._derive_dept_key(clean_dept_name)
                    dept_rec = DepartmentRecord(
                        id=dept_id_val,
                        dept_key=dept_id_val,
                        display_name=clean_dept_name,
                        description="Initial platform department",
                        created_by=uid,
                        created_at=ref_now,
                        updated_at=ref_now,
                    )
                    self._departments[dept_rec.id] = dept_rec
                    self._department_id_by_key[dept_rec.dept_key] = dept_rec.id
                    self._department_members[(dept_rec.id, uid)] = ("owner", ref_now)
                record = UserRecord(
                    id=uid,
                    email=clean_email,
                    display_name=clean_name,
                    dept_id=dept_id_val,
                    requested_dept=dept_id_val,
                    apply_reason="Initial /setup super administrator",
                    is_admin=True,
                    status="active",
                    approved_by="system_setup",
                    approved_at=ref_now,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
                self._users[uid] = record
                self._user_passwords[uid] = clean_hash
                self._user_id_by_email[clean_email] = uid
                if admin_role_id and admin_role_id in self._roles:
                    self._user_roles[uid] = [admin_role_id]
                self._replace_user_scopes_mem(
                    uid,
                    [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)],
                    ref_now,
                )
                return record, dept_rec

        async with self._engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _SETUP_ADVISORY_LOCK_KEY},
            )
            existing = (await conn.execute(select(users.c.id).limit(1))).scalar_one_or_none()
            if existing is not None:
                raise FailClosedError(
                    "SETUP_ALREADY_COMPLETED",
                    "Initial administrator setup has already been completed.",
                )
            dept_rec_pg: DepartmentRecord | None = None
            dept_id_pg = ""
            if clean_dept_name:
                dept_key = self._derive_dept_key(clean_dept_name)
                dept_row = (
                    (
                        await conn.execute(
                            insert(departments)
                            .values(
                                id=dept_key,
                                dept_key=dept_key,
                                display_name=clean_dept_name,
                                description="Initial platform department",
                                created_by=uid,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(departments)
                        )
                    )
                    .mappings()
                    .one()
                )
                dept_rec_pg = _row_to_department(dept_row)
                dept_id_pg = dept_rec_pg.id

            user_row = (
                (
                    await conn.execute(
                        insert(users)
                        .values(
                            id=uid,
                            email=clean_email,
                            display_name=clean_name,
                            password_hash=clean_hash,
                            dept_id=dept_id_pg,
                            requested_dept=dept_id_pg,
                            apply_reason="Initial /setup super administrator",
                            is_admin=True,
                            status="active",
                            approved_by="system_setup",
                            approved_at=ref_now,
                            created_at=ref_now,
                            updated_at=ref_now,
                        )
                        .returning(users)
                    )
                )
                .mappings()
                .one()
            )
            created_user = _row_to_user(user_row)
            if dept_rec_pg is not None:
                await conn.execute(
                    insert(department_members).values(
                        dept_id=dept_rec_pg.id,
                        user_id=created_user.id,
                        member_role="owner",
                        joined_at=ref_now,
                    )
                )
            if admin_role_id:
                await self._replace_user_roles_pg(conn, created_user.id, [admin_role_id], ref_now)
            await self._replace_user_scopes_pg(
                conn,
                created_user.id,
                [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)],
                ref_now,
            )
        return created_user, dept_rec_pg

    async def reset_user_password(
        self,
        user_id: str,
        password_hash: str,
        *,
        now: datetime | None = None,
    ) -> UserRecord:
        """Reset a user's password hash and immediately revoke all active sessions."""
        clean_uid = _strip_required(user_id, "user_id")
        clean_hash = _strip_required(password_hash, "password_hash")
        ref_now = _now_utc(now)
        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            self._user_passwords[clean_uid] = clean_hash
            updated = existing.model_copy(update={"updated_at": ref_now})
            self._users[clean_uid] = updated
            await self.revoke_user_sessions(clean_uid, now=ref_now)
            return updated
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(password_hash=clean_hash, updated_at=ref_now)
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await conn.execute(
                update(user_sessions)
                .where(
                    and_(
                        user_sessions.c.user_id == clean_uid,
                        user_sessions.c.revoked_at.is_(None),
                    )
                )
                .values(revoked_at=ref_now)
            )
        return _row_to_user(row)

    async def create_user(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        requested_dept: str = "",
        apply_reason: str = "",
        is_admin: bool = False,
        status: UserStatus = "pending_approval",
        approved_by: str | None = None,
        approved_at: datetime | None = None,
        user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_email = normalize_email(email)
        clean_name = _strip_required(display_name, "display_name")
        clean_hash = _strip_required(password_hash, "password_hash")
        ref_now = _now_utc(now)
        uid = user_id.strip() if user_id and user_id.strip() else str(uuid.uuid4())
        norm_approved_at = ensure_aware_datetime(approved_at) if approved_at is not None else None

        record = UserRecord(
            id=uid,
            email=clean_email,
            display_name=clean_name,
            dept_id=dept_id.strip(),
            requested_dept=requested_dept.strip(),
            apply_reason=apply_reason.strip(),
            is_admin=is_admin,
            status=status,
            approved_by=approved_by.strip() if approved_by and approved_by.strip() else None,
            approved_at=norm_approved_at,
            created_at=ref_now,
            updated_at=ref_now,
        )
        if self._engine is None:
            if clean_email in self._user_id_by_email:
                raise FailClosedError(
                    "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
                )
            self._users[uid] = record
            self._user_passwords[uid] = clean_hash
            self._user_id_by_email[clean_email] = uid
            return record

        stmt = (
            insert(users)
            .values(
                id=record.id,
                email=record.email,
                display_name=record.display_name,
                password_hash=clean_hash,
                dept_id=record.dept_id,
                requested_dept=record.requested_dept,
                apply_reason=record.apply_reason,
                is_admin=record.is_admin,
                status=record.status,
                approved_by=record.approved_by,
                approved_at=record.approved_at,
                created_at=record.created_at,
                updated_at=record.updated_at,
            )
            .returning(users)
        )
        try:
            async with self._engine.begin() as conn:
                row = (await conn.execute(stmt)).mappings().one()
        except IntegrityError as exc:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            ) from exc
        return _row_to_user(row)

    async def get_user_by_id(self, user_id: str) -> UserRecord | None:
        clean_id = _strip_required(user_id, "user_id")
        if self._engine is None:
            return self._users.get(clean_id)
        stmt = select(users).where(users.c.id == clean_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_user(row) if row is not None else None

    async def get_user_by_email(self, email: str) -> UserRecord | None:
        try:
            clean_email = normalize_email(email)
        except ValueError:
            return None
        if self._engine is None:
            uid = self._user_id_by_email.get(clean_email)
            return self._users.get(uid) if uid is not None else None
        stmt = select(users).where(users.c.email == clean_email)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_user(row) if row is not None else None

    async def get_user_credentials_by_email(self, email: str) -> tuple[UserRecord, str] | None:
        try:
            clean_email = normalize_email(email)
        except ValueError:
            return None
        if self._engine is None:
            uid = self._user_id_by_email.get(clean_email)
            if uid is None:
                return None
            return self._users[uid], self._user_passwords[uid]
        stmt = select(users).where(users.c.email == clean_email)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        if row is None:
            return None
        return _row_to_user(row), str(row["password_hash"])

    async def list_users(
        self,
        *,
        status: UserStatus | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[UserRecord], int]:
        limit, offset = _validate_pagination(limit, offset)
        needle = search.strip().lower() if search and search.strip() else None

        if self._engine is None:
            items = list(self._users.values())
            if status is not None:
                items = [u for u in items if u.status == status]
            if needle is not None:
                items = [
                    u
                    for u in items
                    if needle in u.email.lower()
                    or needle in u.display_name.lower()
                    or needle in u.dept_id.lower()
                    or needle in u.requested_dept.lower()
                ]
            items.sort(key=lambda u: (-u.created_at.timestamp(), u.id))
            return items[offset : offset + limit], len(items)

        conditions: list[Any] = []
        if status is not None:
            conditions.append(users.c.status == status)
        if needle is not None:
            like_pattern = f"%{needle}%"
            conditions.append(
                or_(
                    func.lower(users.c.email).like(like_pattern),
                    func.lower(users.c.display_name).like(like_pattern),
                    func.lower(users.c.dept_id).like(like_pattern),
                    func.lower(users.c.requested_dept).like(like_pattern),
                )
            )
        count_stmt = select(func.count()).select_from(users)
        data_stmt = (
            select(users)
            .order_by(users.c.created_at.desc(), users.c.id.asc())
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
        return [_row_to_user(row) for row in rows], total

    async def _replace_user_roles_pg(
        self,
        conn: AsyncConnection,
        user_id: str,
        role_ids: Sequence[str],
        ref_now: datetime,
    ) -> None:
        unique_ids = list(dict.fromkeys(rid.strip() for rid in role_ids if rid.strip()))
        if unique_ids:
            found_rows = (
                await conn.execute(select(roles.c.id).where(roles.c.id.in_(unique_ids)))
            ).scalars()
            found_set = set(found_rows)
            missing = [rid for rid in unique_ids if rid not in found_set]
            if missing:
                raise RecoverableToolError("ROLE_NOT_FOUND", f"Unknown role IDs: {missing}")
        await conn.execute(delete(user_roles).where(user_roles.c.user_id == user_id))
        for rid in unique_ids:
            await conn.execute(
                insert(user_roles).values(user_id=user_id, role_id=rid, assigned_at=ref_now)
            )

    async def _replace_user_scopes_pg(
        self,
        conn: AsyncConnection,
        user_id: str,
        scopes: Sequence[RlsScopeInput],
        ref_now: datetime,
    ) -> None:
        _check_unique_scopes(scopes)
        await conn.execute(delete(user_rls_scopes).where(user_rls_scopes.c.user_id == user_id))
        for scope in scopes:
            await conn.execute(
                insert(user_rls_scopes).values(
                    id=str(uuid.uuid4()),
                    user_id=user_id,
                    table_fqn=scope.table_fqn,
                    column_name=scope.column_name,
                    op=scope.op,
                    values_json=list(scope.values),
                    allow_all_rows=scope.allow_all_rows,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
            )

    def _replace_user_roles_mem(self, user_id: str, role_ids: Sequence[str]) -> None:
        unique_ids = list(dict.fromkeys(rid.strip() for rid in role_ids if rid.strip()))
        missing = [rid for rid in unique_ids if rid not in self._roles]
        if missing:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Unknown role IDs: {missing}")
        self._user_roles[user_id] = unique_ids

    def _replace_user_scopes_mem(
        self, user_id: str, scopes: Sequence[RlsScopeInput], ref_now: datetime
    ) -> None:
        _check_unique_scopes(scopes)
        self._user_scopes[user_id] = [
            UserRlsScopeRecord(
                id=str(uuid.uuid4()),
                user_id=user_id,
                table_fqn=scope.table_fqn,
                column_name=scope.column_name,
                op=scope.op,
                values=scope.values,
                allow_all_rows=scope.allow_all_rows,
                created_at=ref_now,
                updated_at=ref_now,
            )
            for scope in scopes
        ]

    async def approve_user(
        self,
        user_id: str,
        *,
        approved_by: str,
        dept_id: str,
        role_ids: Sequence[str],
        rls_scopes: Sequence[RlsScopeInput] = (),
        is_admin: bool | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = _strip_required(user_id, "user_id")
        clean_actor = _strip_required(approved_by, "approved_by")
        clean_dept = _strip_required(dept_id, "dept_id")
        if clean_uid == clean_actor and is_admin is False:
            raise FailClosedError(
                "CANNOT_REMOVE_OWN_ADMIN",
                "Administrators cannot revoke their own admin privileges.",
            )
        ref_now = _now_utc(now)

        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            _check_unique_scopes(rls_scopes)
            self._replace_user_roles_mem(clean_uid, role_ids)
            self._replace_user_scopes_mem(clean_uid, rls_scopes, ref_now)
            updated = existing.model_copy(
                update={
                    "dept_id": clean_dept,
                    "status": "active",
                    "is_admin": existing.is_admin if is_admin is None else is_admin,
                    "approved_by": clean_actor,
                    "approved_at": ref_now,
                    "updated_at": ref_now,
                }
            )
            self._users[clean_uid] = updated
            return updated

        async with self._engine.begin() as conn:
            existing_row = (
                (await conn.execute(select(users).where(users.c.id == clean_uid).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if existing_row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await self._replace_user_roles_pg(conn, clean_uid, role_ids, ref_now)
            await self._replace_user_scopes_pg(conn, clean_uid, rls_scopes, ref_now)
            values: dict[str, Any] = {
                "dept_id": clean_dept,
                "status": "active",
                "approved_by": clean_actor,
                "approved_at": ref_now,
                "updated_at": ref_now,
            }
            if is_admin is not None:
                values["is_admin"] = is_admin
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(**values)
                        .returning(users)
                    )
                )
                .mappings()
                .one()
            )
        return _row_to_user(row)

    async def reject_user(
        self,
        user_id: str,
        *,
        rejected_by: str,
        reason: str = "",
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = _strip_required(user_id, "user_id")
        clean_actor = _strip_required(rejected_by, "rejected_by")
        clean_reason = reason.strip()[:500]
        ref_now = _now_utc(now)

        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            updated = existing.model_copy(
                update={
                    "status": "rejected",
                    "approved_by": clean_actor,
                    "approved_at": ref_now,
                    "updated_at": ref_now,
                }
            )
            self._users[clean_uid] = updated
            await self.revoke_user_sessions(clean_uid, now=ref_now)
            if clean_reason:
                _LOGGER.info(
                    "admin.user_rejected",
                    user_id=clean_uid,
                    rejected_by=clean_actor,
                    reason=clean_reason,
                )
            return updated

        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(
                            status="rejected",
                            approved_by=clean_actor,
                            approved_at=ref_now,
                            updated_at=ref_now,
                        )
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await conn.execute(
                update(user_sessions)
                .where(user_sessions.c.user_id == clean_uid, user_sessions.c.revoked_at.is_(None))
                .values(revoked_at=ref_now)
            )
        if clean_reason:
            _LOGGER.info(
                "admin.user_rejected",
                user_id=clean_uid,
                rejected_by=clean_actor,
                reason=clean_reason,
            )
        return _row_to_user(row)

    async def update_user_permissions(
        self,
        user_id: str,
        *,
        dept_id: str | None = None,
        role_ids: Sequence[str] | None = None,
        rls_scopes: Sequence[RlsScopeInput] | None = None,
        is_admin: bool | None = None,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = _strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == clean_uid and is_admin is False:
            raise FailClosedError(
                "CANNOT_REMOVE_OWN_ADMIN",
                "Administrators cannot revoke their own admin privileges.",
            )
        ref_now = _now_utc(now)

        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if rls_scopes is not None:
                _check_unique_scopes(rls_scopes)
            if role_ids is not None:
                self._replace_user_roles_mem(clean_uid, role_ids)
            if rls_scopes is not None:
                self._replace_user_scopes_mem(clean_uid, rls_scopes, ref_now)
            updated = existing.model_copy(
                update={
                    "dept_id": existing.dept_id if dept_id is None else dept_id.strip(),
                    "is_admin": existing.is_admin if is_admin is None else is_admin,
                    "updated_at": ref_now,
                }
            )
            self._users[clean_uid] = updated
            return updated

        async with self._engine.begin() as conn:
            existing_row = (
                (await conn.execute(select(users).where(users.c.id == clean_uid).with_for_update()))
                .mappings()
                .one_or_none()
            )
            if existing_row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if role_ids is not None:
                await self._replace_user_roles_pg(conn, clean_uid, role_ids, ref_now)
            if rls_scopes is not None:
                await self._replace_user_scopes_pg(conn, clean_uid, rls_scopes, ref_now)
            values: dict[str, Any] = {"updated_at": ref_now}
            if dept_id is not None:
                values["dept_id"] = dept_id.strip()
            if is_admin is not None:
                values["is_admin"] = is_admin
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(**values)
                        .returning(users)
                    )
                )
                .mappings()
                .one()
            )
        return _row_to_user(row)

    async def update_user_status(
        self,
        user_id: str,
        *,
        status: UserStatus,
        actor_user_id: str | None = None,
        now: datetime | None = None,
    ) -> UserRecord:
        clean_uid = _strip_required(user_id, "user_id")
        if actor_user_id is not None and actor_user_id.strip() == clean_uid and status != "active":
            raise FailClosedError(
                "CANNOT_DISABLE_SELF",
                "Administrators cannot disable or reject their own active account.",
            )
        ref_now = _now_utc(now)

        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            updated = existing.model_copy(update={"status": status, "updated_at": ref_now})
            self._users[clean_uid] = updated
            if status in {"disabled", "rejected"}:
                await self.revoke_user_sessions(clean_uid, now=ref_now)
            return updated

        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(status=status, updated_at=ref_now)
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if status in {"disabled", "rejected"}:
                await conn.execute(
                    update(user_sessions)
                    .where(
                        user_sessions.c.user_id == clean_uid,
                        user_sessions.c.revoked_at.is_(None),
                    )
                    .values(revoked_at=ref_now)
                )
        return _row_to_user(row)

    # ------------------------------------------------------------------
    # Opaque Sessions
    # ------------------------------------------------------------------

    async def create_session(
        self,
        user_id: str,
        *,
        ttl_hours: int = 168,
        user_agent: str = "",
        ip_addr: str = "",
        now: datetime | None = None,
    ) -> tuple[str, UserSessionRecord]:
        clean_uid = _strip_required(user_id, "user_id")
        if ttl_hours < 1:
            raise ValueError("ttl_hours must be >= 1.")
        ref_now = _now_utc(now)
        raw_token = generate_session_token()
        token_hash = hash_session_token(raw_token)
        record = UserSessionRecord(
            token_hash=token_hash,
            user_id=clean_uid,
            expires_at=ref_now + timedelta(hours=ttl_hours),
            revoked_at=None,
            last_seen_at=ref_now,
            user_agent=user_agent[:512],
            ip_addr=ip_addr[:128],
            created_at=ref_now,
        )
        if self._engine is None:
            if clean_uid not in self._users:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            self._sessions[token_hash] = record
            return raw_token, record

        stmt = (
            insert(user_sessions)
            .values(
                token_hash=record.token_hash,
                user_id=record.user_id,
                expires_at=record.expires_at,
                revoked_at=None,
                last_seen_at=record.last_seen_at,
                user_agent=record.user_agent,
                ip_addr=record.ip_addr,
                created_at=record.created_at,
            )
            .returning(user_sessions)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return raw_token, _row_to_session(row)

    async def get_session_user(
        self,
        raw_token: str,
        *,
        now: datetime | None = None,
        touch: bool = True,
    ) -> tuple[UserRecord, UserSessionRecord] | None:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return None
        ref_now = _now_utc(now)

        if self._engine is None:
            session = self._sessions.get(token_hash)
            if session is None or session.revoked_at is not None or session.expires_at <= ref_now:
                return None
            user = self._users.get(session.user_id)
            if user is None:
                return None
            if touch:
                session = session.model_copy(update={"last_seen_at": ref_now})
                self._sessions[token_hash] = session
            return user, session

        async with self._engine.begin() as conn:
            sess_row = (
                (
                    await conn.execute(
                        select(user_sessions).where(
                            user_sessions.c.token_hash == token_hash,
                            user_sessions.c.revoked_at.is_(None),
                            user_sessions.c.expires_at > ref_now,
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if sess_row is None:
                return None
            user_row = (
                (await conn.execute(select(users).where(users.c.id == str(sess_row["user_id"]))))
                .mappings()
                .one_or_none()
            )
            if user_row is None:
                return None
            if touch:
                sess_row = (
                    (
                        await conn.execute(
                            update(user_sessions)
                            .where(user_sessions.c.token_hash == token_hash)
                            .values(last_seen_at=ref_now)
                            .returning(user_sessions)
                        )
                    )
                    .mappings()
                    .one()
                )
        return _row_to_user(user_row), _row_to_session(sess_row)

    async def revoke_session(self, raw_token: str, *, now: datetime | None = None) -> bool:
        try:
            token_hash = hash_session_token(raw_token)
        except ValueError:
            return False
        ref_now = _now_utc(now)

        if self._engine is None:
            session = self._sessions.get(token_hash)
            if session is None or session.revoked_at is not None:
                return False
            self._sessions[token_hash] = session.model_copy(update={"revoked_at": ref_now})
            return True

        stmt = (
            update(user_sessions)
            .where(
                user_sessions.c.token_hash == token_hash,
                user_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=ref_now)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0) > 0

    async def revoke_user_sessions(self, user_id: str, *, now: datetime | None = None) -> int:
        clean_uid = _strip_required(user_id, "user_id")
        ref_now = _now_utc(now)

        if self._engine is None:
            revoked = 0
            for token_hash, session in list(self._sessions.items()):
                if session.user_id == clean_uid and session.revoked_at is None:
                    self._sessions[token_hash] = session.model_copy(update={"revoked_at": ref_now})
                    revoked += 1
            return revoked

        stmt = (
            update(user_sessions)
            .where(
                user_sessions.c.user_id == clean_uid,
                user_sessions.c.revoked_at.is_(None),
            )
            .values(revoked_at=ref_now)
        )
        async with self._engine.begin() as conn:
            result = await conn.execute(stmt)
        return int(result.rowcount or 0)

    # ------------------------------------------------------------------
    # Roles, Table Grants, RLS Scopes & Live UserContext
    # ------------------------------------------------------------------

    async def upsert_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        dept_id: str | None = None,
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        role_id: str | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        clean_key = _strip_required(role_key, "role_key").lower()
        clean_name = _strip_required(display_name, "display_name")
        clean_dept = dept_id.strip() if dept_id and dept_id.strip() else None
        ref_now = _now_utc(now)

        if self._engine is None:
            existing_id = self._role_id_by_key.get(clean_key)
            rid = (
                existing_id
                if existing_id is not None
                else (role_id.strip() if role_id and role_id.strip() else str(uuid.uuid4()))
            )
            existing_role = self._roles.get(rid)
            role_rec = RoleRecord(
                id=rid,
                role_key=clean_key,
                display_name=clean_name,
                description=description.strip(),
                dept_id=clean_dept,
                is_system=is_system,
                created_at=existing_role.created_at if existing_role is not None else ref_now,
                updated_at=ref_now,
            )
            self._roles[rid] = role_rec
            self._role_id_by_key[clean_key] = rid
            if table_grants is not None:
                deduped: dict[str, RoleTableGrantRecord] = {}
                for grant in table_grants:
                    deduped[grant.table_fqn] = grant.model_copy(
                        update={
                            "id": grant.id or str(uuid.uuid4()),
                            "role_id": rid,
                            "created_at": grant.created_at or ref_now,
                            "updated_at": ref_now,
                        }
                    )
                self._role_grants[rid] = [deduped[k] for k in sorted(deduped)]
            return RoleWithGrants(
                role=role_rec,
                table_grants=tuple(self._role_grants.get(rid, ())),
            )

        async with self._engine.begin() as conn:
            rid = role_id.strip() if role_id and role_id.strip() else str(uuid.uuid4())
            role_stmt = (
                pg_insert(roles)
                .values(
                    id=rid,
                    role_key=clean_key,
                    display_name=clean_name,
                    description=description.strip(),
                    dept_id=clean_dept,
                    is_system=is_system,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
                .on_conflict_do_update(
                    index_elements=[roles.c.role_key],
                    set_={
                        "display_name": clean_name,
                        "description": description.strip(),
                        "dept_id": clean_dept,
                        "is_system": is_system,
                        "updated_at": ref_now,
                    },
                )
                .returning(roles)
            )
            role_row = (await conn.execute(role_stmt)).mappings().one()
            resolved_role = _row_to_role(role_row)

            if table_grants is not None:
                await conn.execute(
                    delete(role_table_grants).where(role_table_grants.c.role_id == resolved_role.id)
                )
                deduped_pg: dict[str, RoleTableGrantRecord] = {g.table_fqn: g for g in table_grants}
                for tbl_fqn in sorted(deduped_pg):
                    grant = deduped_pg[tbl_fqn]
                    await conn.execute(
                        insert(role_table_grants).values(
                            id=grant.id or str(uuid.uuid4()),
                            role_id=resolved_role.id,
                            table_fqn=grant.table_fqn,
                            allowed_columns=list(grant.allowed_columns),
                            pii_columns=list(grant.pii_columns),
                            required_rls_columns=list(grant.required_rls_columns),
                            fixed_row_filters=[
                                rf.model_dump(mode="json") for rf in grant.fixed_row_filters
                            ],
                            allow_all_rows=grant.allow_all_rows,
                            created_at=ref_now,
                            updated_at=ref_now,
                        )
                    )

            grant_rows = (
                (
                    await conn.execute(
                        select(role_table_grants)
                        .where(role_table_grants.c.role_id == resolved_role.id)
                        .order_by(role_table_grants.c.table_fqn.asc())
                    )
                )
                .mappings()
                .all()
            )
        return RoleWithGrants(
            role=resolved_role,
            table_grants=tuple(_row_to_role_grant(r) for r in grant_rows),
        )

    async def create_role(
        self,
        *,
        role_key: str,
        display_name: str,
        description: str = "",
        dept_id: str | None = None,
        is_system: bool = False,
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        """Atomically insert a new role (failing closed with ROLE_KEY_EXISTS on conflict)."""
        clean_key = _strip_required(role_key, "role_key").lower()
        clean_name = _strip_required(display_name, "display_name")
        clean_dept = dept_id.strip() if dept_id and dept_id.strip() else None
        ref_now = _now_utc(now)
        if self._engine is None:
            if clean_key in self._role_id_by_key:
                raise FailClosedError("ROLE_KEY_EXISTS", f"Role key '{clean_key}' already exists.")
            return await self.upsert_role(
                role_key=clean_key,
                display_name=clean_name,
                description=description,
                dept_id=clean_dept,
                is_system=is_system,
                table_grants=table_grants,
                now=ref_now,
            )

        rid = str(uuid.uuid4())
        try:
            async with self._engine.begin() as conn:
                role_row = (
                    (
                        await conn.execute(
                            insert(roles)
                            .values(
                                id=rid,
                                role_key=clean_key,
                                display_name=clean_name,
                                description=description.strip(),
                                dept_id=clean_dept,
                                is_system=is_system,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(roles)
                        )
                    )
                    .mappings()
                    .one()
                )
                resolved_role = _row_to_role(role_row)
                if table_grants is not None:
                    deduped_pg: dict[str, RoleTableGrantRecord] = {
                        g.table_fqn: g for g in table_grants
                    }
                    for tbl_fqn in sorted(deduped_pg):
                        grant = deduped_pg[tbl_fqn]
                        await conn.execute(
                            insert(role_table_grants).values(
                                id=grant.id or str(uuid.uuid4()),
                                role_id=resolved_role.id,
                                table_fqn=grant.table_fqn,
                                allowed_columns=list(grant.allowed_columns),
                                pii_columns=list(grant.pii_columns),
                                required_rls_columns=list(grant.required_rls_columns),
                                fixed_row_filters=[
                                    rf.model_dump(mode="json") for rf in grant.fixed_row_filters
                                ],
                                allow_all_rows=grant.allow_all_rows,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                        )
                grant_rows = (
                    (
                        await conn.execute(
                            select(role_table_grants)
                            .where(role_table_grants.c.role_id == resolved_role.id)
                            .order_by(role_table_grants.c.table_fqn.asc())
                        )
                    )
                    .mappings()
                    .all()
                )
        except IntegrityError as exc:
            raise FailClosedError(
                "ROLE_KEY_EXISTS", f"Role key '{clean_key}' already exists."
            ) from exc
        return RoleWithGrants(
            role=resolved_role,
            table_grants=tuple(_row_to_role_grant(r) for r in grant_rows),
        )

    async def create_user_with_access(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        dept_id: str = "",
        is_admin: bool = False,
        approved_by: str = "",
        role_ids: Sequence[str] = (),
        rls_scopes: Sequence[RlsScopeInput] = (),
        now: datetime | None = None,
    ) -> UserRecord:
        """Atomically create an active user with initial roles and RLS scopes in one transaction."""
        clean_email = normalize_email(email)
        clean_name = _strip_required(display_name, "display_name")
        clean_hash = _strip_required(password_hash, "password_hash")
        clean_dept = dept_id.strip().lower()
        ref_now = _now_utc(now)
        uid = str(uuid.uuid4())
        if self._engine is None:
            if clean_email in self._user_id_by_email:
                raise FailClosedError(
                    "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
                )
            for rid in role_ids:
                if rid not in self._roles:
                    raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{rid}' does not exist.")
            created = await self.create_user(
                email=clean_email,
                display_name=clean_name,
                password_hash=clean_hash,
                dept_id=clean_dept,
                requested_dept=clean_dept,
                is_admin=is_admin,
                status="active",
                approved_by=approved_by,
                approved_at=ref_now,
                now=ref_now,
            )
            if role_ids:
                await self.set_user_roles(created.id, role_ids, now=ref_now)
            if rls_scopes:
                await self.set_user_rls_scopes(created.id, rls_scopes, now=ref_now)
            return created

        try:
            async with self._engine.begin() as conn:
                user_row = (
                    (
                        await conn.execute(
                            insert(users)
                            .values(
                                id=uid,
                                email=clean_email,
                                display_name=clean_name,
                                password_hash=clean_hash,
                                dept_id=clean_dept,
                                requested_dept=clean_dept,
                                apply_reason="",
                                is_admin=is_admin,
                                status="active",
                                approved_by=approved_by.strip() or None,
                                approved_at=ref_now,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(users)
                        )
                    )
                    .mappings()
                    .one()
                )
                if role_ids:
                    await self._replace_user_roles_pg(conn, uid, role_ids, ref_now)
                if rls_scopes:
                    await self._replace_user_scopes_pg(conn, uid, rls_scopes, ref_now)
        except IntegrityError as exc:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            ) from exc
        return _row_to_user(user_row)

    async def update_role_by_id(
        self,
        role_id: str,
        *,
        display_name: str,
        description: str = "",
        table_grants: Sequence[RoleTableGrantRecord] | None = None,
        now: datetime | None = None,
    ) -> RoleWithGrants:
        """Update an existing role's display metadata and table grants by role ID."""
        existing = await self.get_role_by_id(role_id)
        if existing is None:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
        return await self.upsert_role(
            role_key=existing.role.role_key,
            display_name=display_name,
            description=description,
            dept_id=existing.role.dept_id,
            is_system=existing.role.is_system,
            table_grants=table_grants,
            role_id=existing.role.id,
            now=now,
        )

    async def delete_role(self, role_id: str) -> None:
        """Delete a non-system role and cascade-clean its grants and user bindings."""
        existing = await self.get_role_by_id(role_id)
        if existing is None:
            raise RecoverableToolError("ROLE_NOT_FOUND", f"Role '{role_id}' does not exist.")
        if existing.role.is_system:
            raise FailClosedError(
                "SYSTEM_ROLE_PROTECTED",
                f"System role '{existing.role.role_key}' cannot be deleted.",
            )
        if self._engine is None:
            self._roles.pop(existing.role.id, None)
            self._role_id_by_key.pop(existing.role.role_key, None)
            self._role_grants.pop(existing.role.id, None)
            for uid, rids in list(self._user_roles.items()):
                self._user_roles[uid] = [rid for rid in rids if rid != existing.role.id]
            return
        async with self._engine.begin() as conn:
            await conn.execute(delete(roles).where(roles.c.id == existing.role.id))

    async def get_role_by_key(self, role_key: str) -> RoleWithGrants | None:
        clean_key = _strip_required(role_key, "role_key").lower()
        if self._engine is None:
            rid = self._role_id_by_key.get(clean_key)
            if rid is None:
                return None
            return RoleWithGrants(
                role=self._roles[rid],
                table_grants=tuple(self._role_grants.get(rid, ())),
            )
        async with self._engine.connect() as conn:
            role_row = (
                (await conn.execute(select(roles).where(roles.c.role_key == clean_key)))
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                return None
            resolved_role = _row_to_role(role_row)
            grant_rows = (
                (
                    await conn.execute(
                        select(role_table_grants)
                        .where(role_table_grants.c.role_id == resolved_role.id)
                        .order_by(role_table_grants.c.table_fqn.asc())
                    )
                )
                .mappings()
                .all()
            )
        return RoleWithGrants(
            role=resolved_role,
            table_grants=tuple(_row_to_role_grant(r) for r in grant_rows),
        )

    async def get_role_by_id(self, role_id: str) -> RoleWithGrants | None:
        clean_id = _strip_required(role_id, "role_id")
        if self._engine is None:
            role_rec = self._roles.get(clean_id)
            if role_rec is None:
                return None
            return RoleWithGrants(
                role=role_rec,
                table_grants=tuple(self._role_grants.get(clean_id, ())),
            )
        async with self._engine.connect() as conn:
            role_row = (
                (await conn.execute(select(roles).where(roles.c.id == clean_id)))
                .mappings()
                .one_or_none()
            )
            if role_row is None:
                return None
            resolved_role = _row_to_role(role_row)
            grant_rows = (
                (
                    await conn.execute(
                        select(role_table_grants)
                        .where(role_table_grants.c.role_id == resolved_role.id)
                        .order_by(role_table_grants.c.table_fqn.asc())
                    )
                )
                .mappings()
                .all()
            )
        return RoleWithGrants(
            role=resolved_role,
            table_grants=tuple(_row_to_role_grant(r) for r in grant_rows),
        )

    async def list_roles(
        self,
        *,
        dept_id: str | None = None,
        include_global: bool = True,
    ) -> list[RoleWithGrants]:
        clean_dept = dept_id.strip() if dept_id and dept_id.strip() else None
        if self._engine is None:
            ordered = sorted(self._roles.values(), key=lambda r: r.role_key)
            filtered: list[RoleRecord] = []
            for role in ordered:
                if clean_dept is None:
                    filtered.append(role)
                elif role.dept_id == clean_dept or (include_global and role.dept_id is None):
                    filtered.append(role)
            return [
                RoleWithGrants(role=role, table_grants=tuple(self._role_grants.get(role.id, ())))
                for role in filtered
            ]
        role_stmt = select(roles).order_by(roles.c.role_key.asc())
        if clean_dept is not None:
            if include_global:
                role_stmt = role_stmt.where(
                    or_(roles.c.dept_id == clean_dept, roles.c.dept_id.is_(None))
                )
            else:
                role_stmt = role_stmt.where(roles.c.dept_id == clean_dept)
        async with self._engine.connect() as conn:
            role_rows = (await conn.execute(role_stmt)).mappings().all()
            role_ids = [str(r["id"]) for r in role_rows]
            if role_ids:
                grant_rows = (
                    (
                        await conn.execute(
                            select(role_table_grants)
                            .where(role_table_grants.c.role_id.in_(role_ids))
                            .order_by(role_table_grants.c.table_fqn.asc())
                        )
                    )
                    .mappings()
                    .all()
                )
            else:
                grant_rows = []
        grants_by_role: dict[str, list[RoleTableGrantRecord]] = {}
        for row in grant_rows:
            grant = _row_to_role_grant(row)
            grants_by_role.setdefault(grant.role_id, []).append(grant)
        return [
            RoleWithGrants(
                role=_row_to_role(row),
                table_grants=tuple(grants_by_role.get(str(row["id"]), ())),
            )
            for row in role_rows
        ]

    async def get_user_roles(self, user_id: str) -> list[RoleRecord]:
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            rids = self._user_roles.get(clean_uid, ())
            found = [self._roles[rid] for rid in rids if rid in self._roles]
            return sorted(found, key=lambda r: r.role_key)
        stmt = (
            select(roles)
            .join(user_roles, roles.c.id == user_roles.c.role_id)
            .where(user_roles.c.user_id == clean_uid)
            .order_by(roles.c.role_key.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_role(row) for row in rows]

    async def get_user_rls_scopes(self, user_id: str) -> list[UserRlsScopeRecord]:
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            scopes = list(self._user_scopes.get(clean_uid, ()))
            return sorted(scopes, key=lambda s: (s.table_fqn, s.column_name))
        stmt = (
            select(user_rls_scopes)
            .where(user_rls_scopes.c.user_id == clean_uid)
            .order_by(user_rls_scopes.c.table_fqn.asc(), user_rls_scopes.c.column_name.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_rls_scope(row) for row in rows]

    async def set_user_roles(
        self,
        user_id: str,
        role_ids: Sequence[str],
        *,
        now: datetime | None = None,
    ) -> list[RoleRecord]:
        clean_uid = _strip_required(user_id, "user_id")
        ref_now = _now_utc(now)
        if self._engine is None:
            if clean_uid not in self._users:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            self._replace_user_roles_mem(clean_uid, role_ids)
            return await self.get_user_roles(clean_uid)
        async with self._engine.begin() as conn:
            exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await self._replace_user_roles_pg(conn, clean_uid, role_ids, ref_now)
        return await self.get_user_roles(clean_uid)

    async def set_user_rls_scopes(
        self,
        user_id: str,
        scopes: Sequence[RlsScopeInput],
        *,
        now: datetime | None = None,
    ) -> list[UserRlsScopeRecord]:
        clean_uid = _strip_required(user_id, "user_id")
        ref_now = _now_utc(now)
        if self._engine is None:
            if clean_uid not in self._users:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            self._replace_user_scopes_mem(clean_uid, scopes, ref_now)
            return await self.get_user_rls_scopes(clean_uid)
        async with self._engine.begin() as conn:
            exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            await self._replace_user_scopes_pg(conn, clean_uid, scopes, ref_now)
        return await self.get_user_rls_scopes(clean_uid)

    async def replace_user_rls_scopes_for_tables(
        self,
        user_id: str,
        allowed_tables: Collection[str],
        scopes: Sequence[RlsScopeInput],
        *,
        now: datetime | None = None,
    ) -> list[UserRlsScopeRecord]:
        """Replace user RLS scopes strictly for a bounded set of department-granted tables."""
        clean_uid = _strip_required(user_id, "user_id")
        table_set = {
            t.strip().lower() for t in allowed_tables if t and t.strip() and t.strip() != "*"
        }
        ref_now = _now_utc(now)
        for scope in scopes:
            if scope.allow_all_rows or scope.table_fqn == "*" or scope.column_name == "*":
                raise FailClosedError(
                    "DEPARTMENT_SCOPE_FORBIDDEN",
                    "Department admins cannot grant allow_all_rows or wildcard RLS scopes.",
                )
            if scope.table_fqn not in table_set:
                raise FailClosedError(
                    "DEPARTMENT_SCOPE_FORBIDDEN",
                    f"Table '{scope.table_fqn}' is outside this department's granted tables.",
                )

        if self._engine is None:
            if clean_uid not in self._users:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            kept = [s for s in self._user_scopes.get(clean_uid, ()) if s.table_fqn not in table_set]
            added = [
                UserRlsScopeRecord(
                    id=str(uuid.uuid4()),
                    user_id=clean_uid,
                    table_fqn=s.table_fqn,
                    column_name=s.column_name,
                    op=s.op,
                    values=s.values,
                    allow_all_rows=False,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
                for s in scopes
            ]
            self._user_scopes[clean_uid] = [*kept, *added]
            return await self.get_user_rls_scopes(clean_uid)

        async with self._engine.begin() as conn:
            exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            if table_set:
                await conn.execute(
                    delete(user_rls_scopes).where(
                        and_(
                            user_rls_scopes.c.user_id == clean_uid,
                            user_rls_scopes.c.table_fqn.in_(sorted(table_set)),
                        )
                    )
                )
            for scope in scopes:
                await conn.execute(
                    insert(user_rls_scopes).values(
                        id=str(uuid.uuid4()),
                        user_id=clean_uid,
                        table_fqn=scope.table_fqn,
                        column_name=scope.column_name,
                        op=scope.op,
                        values=list(scope.values),
                        allow_all_rows=False,
                        created_at=ref_now,
                        updated_at=ref_now,
                    )
                )
        return await self.get_user_rls_scopes(clean_uid)

    async def get_semantic_column_policies(
        self, table_fqns: Collection[str]
    ) -> dict[str, tuple[frozenset[str], frozenset[str]]]:
        """Fetch (forbidden_columns, pii_columns) per table_fqn from semantic_columns."""
        normalized = sorted({t.strip().lower() for t in table_fqns if t and t.strip()})
        if not normalized or self._engine is None:
            return {}
        stmt = (
            select(
                func.lower(semantic_tables.c.table_fqn).label("table_fqn"),
                func.lower(semantic_columns.c.column_name).label("column_name"),
                semantic_columns.c.is_forbidden,
                semantic_columns.c.is_pii,
            )
            .join(semantic_tables, semantic_columns.c.table_id == semantic_tables.c.id)
            .where(
                and_(
                    func.lower(semantic_tables.c.table_fqn).in_(normalized),
                    or_(
                        semantic_columns.c.is_forbidden.is_(True),
                        semantic_columns.c.is_pii.is_(True),
                    ),
                )
            )
        )
        forbidden_by_tbl: dict[str, set[str]] = {}
        pii_by_tbl: dict[str, set[str]] = {}
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        for row in rows:
            tbl = str(row["table_fqn"])
            col = str(row["column_name"])
            if bool(row["is_forbidden"]):
                forbidden_by_tbl.setdefault(tbl, set()).add(col)
            if bool(row["is_pii"]):
                pii_by_tbl.setdefault(tbl, set()).add(col)
        all_tbls = set(forbidden_by_tbl) | set(pii_by_tbl)
        return {
            tbl: (
                frozenset(forbidden_by_tbl.get(tbl, ())),
                frozenset(pii_by_tbl.get(tbl, ())),
            )
            for tbl in all_tbls
        }

    async def get_user_access_bundle(
        self, user_or_id: UserRecord | str
    ) -> tuple[UserRecord, list[RoleRecord], list[UserRlsScopeRecord], UserContext]:
        if isinstance(user_or_id, UserRecord):
            user = user_or_id
        else:
            found = await self.get_user_by_id(user_or_id)
            if found is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{user_or_id}' does not exist.")
            user = found

        if self._engine is None:
            user_roles_list = await self.get_user_roles(user.id)
            role_grants_list: list[RoleTableGrantRecord] = [
                grant for role in user_roles_list for grant in self._role_grants.get(role.id, ())
            ]
            scopes_list = await self.get_user_rls_scopes(user.id)
            ceilings = (
                list(self._department_table_grants.get(user.dept_id.strip(), ()))
                if user.dept_id.strip()
                else []
            )
            ctx = resolve_user_context(
                user,
                user_roles_list,
                role_grants_list,
                scopes_list,
                dept_ceilings=ceilings,
            )
            return user, user_roles_list, scopes_list, ctx

        async with self._engine.connect() as conn:
            role_rows = (
                (
                    await conn.execute(
                        select(roles)
                        .join(user_roles, roles.c.id == user_roles.c.role_id)
                        .where(user_roles.c.user_id == user.id)
                        .order_by(roles.c.role_key.asc())
                    )
                )
                .mappings()
                .all()
            )
            user_roles_list = [_row_to_role(r) for r in role_rows]
            role_ids = [r.id for r in user_roles_list]
            if role_ids:
                grant_rows = (
                    (
                        await conn.execute(
                            select(role_table_grants)
                            .where(role_table_grants.c.role_id.in_(role_ids))
                            .order_by(role_table_grants.c.table_fqn.asc())
                        )
                    )
                    .mappings()
                    .all()
                )
                role_grants_list = [_row_to_role_grant(r) for r in grant_rows]
            else:
                role_grants_list = []
            scope_rows = (
                (
                    await conn.execute(
                        select(user_rls_scopes)
                        .where(user_rls_scopes.c.user_id == user.id)
                        .order_by(
                            user_rls_scopes.c.table_fqn.asc(),
                            user_rls_scopes.c.column_name.asc(),
                        )
                    )
                )
                .mappings()
                .all()
            )
            scopes_list = [_row_to_rls_scope(r) for r in scope_rows]
            ceilings_pg: list[DepartmentTableGrantRecord] = []
            if user.dept_id.strip():
                ceiling_rows = (
                    (
                        await conn.execute(
                            select(department_table_grants)
                            .where(department_table_grants.c.dept_id == user.dept_id.strip())
                            .order_by(department_table_grants.c.table_fqn.asc())
                        )
                    )
                    .mappings()
                    .all()
                )
                ceilings_pg = [_row_to_dept_table_grant(r) for r in ceiling_rows]
            granted_tables = sorted({g.table_fqn for g in role_grants_list})
            sem_policies_pg: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
            if granted_tables:
                sem_rows = (
                    (
                        await conn.execute(
                            select(
                                func.lower(semantic_tables.c.table_fqn).label("table_fqn"),
                                func.lower(semantic_columns.c.column_name).label("column_name"),
                                semantic_columns.c.is_forbidden,
                                semantic_columns.c.is_pii,
                            )
                            .join(
                                semantic_tables,
                                semantic_columns.c.table_id == semantic_tables.c.id,
                            )
                            .where(
                                and_(
                                    func.lower(semantic_tables.c.table_fqn).in_(granted_tables),
                                    or_(
                                        semantic_columns.c.is_forbidden.is_(True),
                                        semantic_columns.c.is_pii.is_(True),
                                    ),
                                )
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
                forb_map: dict[str, set[str]] = {}
                pii_map: dict[str, set[str]] = {}
                for srow in sem_rows:
                    stbl = str(srow["table_fqn"])
                    scol = str(srow["column_name"])
                    if bool(srow["is_forbidden"]):
                        forb_map.setdefault(stbl, set()).add(scol)
                    if bool(srow["is_pii"]):
                        pii_map.setdefault(stbl, set()).add(scol)
                for stbl in set(forb_map) | set(pii_map):
                    sem_policies_pg[stbl] = (
                        frozenset(forb_map.get(stbl, ())),
                        frozenset(pii_map.get(stbl, ())),
                    )
        ctx = resolve_user_context(
            user,
            user_roles_list,
            role_grants_list,
            scopes_list,
            dept_ceilings=ceilings_pg,
            semantic_column_policies=sem_policies_pg,
        )
        return user, user_roles_list, scopes_list, ctx

    async def resolve_user_context_for_user(self, user_or_id: UserRecord | str) -> UserContext:
        _, _, _, ctx = await self.get_user_access_bundle(user_or_id)
        return ctx

    # ------------------------------------------------------------------
    # Chat Sessions & Chat Turns (Strict Ownership / Anti-IDOR)
    # ------------------------------------------------------------------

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
        clean_uid = _strip_required(user_id, "user_id")
        sid = (
            session_id.strip() if session_id and session_id.strip() else f"sess_{uuid.uuid4().hex}"
        )
        ref_now = _now_utc(now)
        record = ChatSessionRecord(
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
        if self._engine is None:
            self._chat_sessions[sid] = record
            return record

        stmt = (
            insert(chat_sessions)
            .values(
                session_id=record.session_id,
                user_id=record.user_id,
                dept_id=record.dept_id,
                title=record.title,
                last_mode=record.last_mode,
                status=record.status,
                pending_interrupt_json=None,
                created_at=record.created_at,
                updated_at=record.updated_at,
            )
            .returning(chat_sessions)
        )
        async with self._engine.begin() as conn:
            row = (await conn.execute(stmt)).mappings().one()
        return _row_to_chat_session(row)

    async def get_chat_session(self, session_id: str, *, user_id: str) -> ChatSessionRecord | None:
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            session = self._chat_sessions.get(clean_sid)
            if session is None or session.user_id != clean_uid:
                return None
            return session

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
        clean_uid = _strip_required(user_id, "user_id")
        limit, offset = _validate_pagination(limit, offset)
        if self._engine is None:
            owned = [s for s in self._chat_sessions.values() if s.user_id == clean_uid]
            owned.sort(key=lambda s: (-s.updated_at.timestamp(), s.session_id))
            return owned[offset : offset + limit], len(owned)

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
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        ref_now = _now_utc(now)

        if self._engine is None:
            session = self._chat_sessions.get(clean_sid)
            if session is None or session.user_id != clean_uid:
                return None
            updates: dict[str, Any] = {"updated_at": ref_now}
            if title is not None:
                updates["title"] = title.strip()[:160]
            if last_mode is not None:
                updates["last_mode"] = last_mode.strip() or session.last_mode
            if status is not None:
                updates["status"] = status.strip() or session.status
            if pending_interrupt_json is not _UNSET:
                updates["pending_interrupt_json"] = (
                    dict(pending_interrupt_json) if pending_interrupt_json is not None else None
                )
            updated = session.model_copy(update=updates)
            self._chat_sessions[clean_sid] = updated
            return updated

        values: dict[str, Any] = {"updated_at": ref_now}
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
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            session = self._chat_sessions.get(clean_sid)
            if session is None or session.user_id != clean_uid:
                return False
            del self._chat_sessions[clean_sid]
            for tid, turn in list(self._chat_turns.items()):
                if turn.session_id == clean_sid:
                    del self._chat_turns[tid]
            return True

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
        requested_mode: str = "auto",
        resolved_mode: str = "fast",
        status: str = "ok",
        summary_text: str = "",
        report_markdown: str = "",
        is_report: bool | None = None,
        report_title: str = "",
        judge_status: str = "skipped",
        risk_banner: str | None = None,
        sql_events: Sequence[Mapping[str, Any]] = (),
        chart_blocks: Sequence[Mapping[str, Any]] = (),
        chart_snapshots: Mapping[str, Any] | None = None,
        provenance: Sequence[Mapping[str, Any] | ProvenanceEntry] | None = None,
        proposed_preferences: Sequence[Any] = (),
        active_obj_ids: Sequence[str] = (),
        token_usage: Mapping[str, Any] | None = None,
        latency_ms: float = 0.0,
        turn_id: str | None = None,
        now: datetime | None = None,
    ) -> ChatTurnRecord:
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        clean_question = _strip_required(question, "question")
        ref_now = _now_utc(now)
        tid = turn_id.strip() if turn_id and turn_id.strip() else f"turn_{uuid.uuid4().hex}"

        sql_events_list = [dict(item) for item in sql_events]
        chart_blocks_list = [dict(item) for item in chart_blocks]
        snapshots_dict = dict(chart_snapshots) if chart_snapshots else {}
        provenance_list: list[dict[str, Any]] = []
        if provenance:
            for item in provenance:
                if isinstance(item, ProvenanceEntry):
                    provenance_list.append(item.model_dump(mode="json"))
                else:
                    provenance_list.append(dict(item))

        effective_is_report = (
            bool(chart_blocks_list) or resolved_mode == "deep"
            if is_report is None
            else bool(is_report)
        )
        effective_title = (
            _derive_report_title(report_title, report_markdown, chart_blocks_list, clean_question)
            if effective_is_report
            else report_title.strip()[:120]
        )
        effective_summary = summary_text.strip() or report_markdown.strip()[:240]

        if self._engine is None:
            session = self._chat_sessions.get(clean_sid)
            if session is None or session.user_id != clean_uid:
                raise FailClosedError(
                    "SESSION_OWNERSHIP_VIOLATION",
                    f"Chat session '{clean_sid}' does not exist or is not owned by user.",
                )
            existing_indices = [
                t.turn_index for t in self._chat_turns.values() if t.session_id == clean_sid
            ]
            next_index = (max(existing_indices) + 1) if existing_indices else 1
            record = ChatTurnRecord(
                id=tid,
                session_id=clean_sid,
                user_id=clean_uid,
                turn_index=next_index,
                trace_id=trace_id.strip(),
                question=clean_question,
                requested_mode=requested_mode.strip() or "auto",
                resolved_mode=resolved_mode.strip() or "fast",
                status=status.strip() or "ok",
                summary_text=effective_summary,
                report_markdown=report_markdown,
                is_report=effective_is_report,
                report_title=effective_title,
                judge_status=judge_status.strip() or "skipped",
                risk_banner=risk_banner,
                sql_events_json=sql_events_list,
                chart_blocks_json=chart_blocks_list,
                chart_snapshots_json=snapshots_dict,
                provenance_json=provenance_list,
                proposed_preferences_json=list(proposed_preferences),
                active_obj_ids_json=[str(x) for x in active_obj_ids],
                token_usage_json=dict(token_usage) if token_usage else {},
                latency_ms=float(latency_ms),
                created_at=ref_now,
            )
            self._chat_turns[tid] = record
            self._chat_sessions[clean_sid] = session.model_copy(
                update={
                    "title": session.title or clean_question[:80],
                    "last_mode": requested_mode.strip() or session.last_mode,
                    "status": "active",
                    "pending_interrupt_json": None,
                    "updated_at": ref_now,
                }
            )
            return record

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
                            requested_mode=requested_mode.strip() or "auto",
                            resolved_mode=resolved_mode.strip() or "fast",
                            status=status.strip() or "ok",
                            summary_text=effective_summary,
                            report_markdown=report_markdown,
                            is_report=effective_is_report,
                            report_title=effective_title,
                            judge_status=judge_status.strip() or "skipped",
                            risk_banner=risk_banner,
                            sql_events_json=sql_events_list,
                            chart_blocks_json=chart_blocks_list,
                            chart_snapshots_json=snapshots_dict,
                            provenance_json=provenance_list,
                            proposed_preferences_json=list(proposed_preferences),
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
                    last_mode=requested_mode.strip() or str(sess_row["last_mode"] or "auto"),
                    status="active",
                    pending_interrupt_json=None,
                    updated_at=ref_now,
                )
            )
        return _row_to_chat_turn(turn_row)

    async def list_session_turns(self, session_id: str, *, user_id: str) -> list[ChatTurnRecord]:
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            session = self._chat_sessions.get(clean_sid)
            if session is None or session.user_id != clean_uid:
                return []
            turns = [
                t
                for t in self._chat_turns.values()
                if t.session_id == clean_sid and t.user_id == clean_uid
            ]
            turns.sort(key=lambda t: (t.turn_index, t.created_at))
            return turns

        stmt = (
            select(chat_turns)
            .where(chat_turns.c.session_id == clean_sid, chat_turns.c.user_id == clean_uid)
            .order_by(chat_turns.c.turn_index.asc(), chat_turns.c.created_at.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [_row_to_chat_turn(r) for r in rows]

    async def list_reports(
        self,
        user_id: str,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ReportSummaryRecord], int]:
        clean_uid = _strip_required(user_id, "user_id")
        limit, offset = _validate_pagination(limit, offset)
        if self._engine is None:
            turns = [t for t in self._chat_turns.values() if t.user_id == clean_uid and t.is_report]
            turns.sort(key=lambda t: (-t.created_at.timestamp(), t.id))
            page = turns[offset : offset + limit]
            return [_turn_to_report_summary(t) for t in page], len(turns)

        cond = and_(chat_turns.c.user_id == clean_uid, chat_turns.c.is_report.is_(True))
        count_stmt = select(func.count()).select_from(chat_turns).where(cond)
        data_stmt = (
            select(
                chat_turns.c.id,
                chat_turns.c.session_id,
                chat_turns.c.trace_id,
                chat_turns.c.question,
                chat_turns.c.report_title,
                chat_turns.c.summary_text,
                chat_turns.c.resolved_mode,
                chat_turns.c.judge_status,
                chat_turns.c.risk_banner,
                func.jsonb_array_length(chat_turns.c.chart_blocks_json).label("chart_count"),
                (chat_turns.c.chart_snapshots_json != text("'{}'::jsonb")).label("has_snapshot"),
                chat_turns.c.created_at,
            )
            .where(cond)
            .order_by(chat_turns.c.created_at.desc(), chat_turns.c.id.asc())
            .limit(limit)
            .offset(offset)
        )
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [_row_to_report_summary(r) for r in rows], total

    async def get_report_turn(self, turn_id: str, *, user_id: str) -> ChatTurnRecord | None:
        clean_tid = _strip_required(turn_id, "turn_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            turn = self._chat_turns.get(clean_tid)
            if turn is None or turn.user_id != clean_uid:
                return None
            return turn

        stmt = select(chat_turns).where(
            chat_turns.c.id == clean_tid,
            chat_turns.c.user_id == clean_uid,
        )
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_chat_turn(row) if row is not None else None

    # ------------------------------------------------------------------
    # Bounded Snapshots, 0-Token Provenance & Owner-Verified Row Reader
    # ------------------------------------------------------------------

    def build_chart_snapshots(
        self,
        objects: Sequence[DataObjectMeta],
        *,
        target_obj_ids: Collection[str] | None = None,
        pii_columns_by_obj: Mapping[str, frozenset[str]] | None = None,
        now: datetime | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Capture bounded (<= max_snapshot_rows, <= max_snapshot_cell_chars) JSON snapshots."""
        if self._parquet_store is None or not objects:
            return {}
        target_set = set(target_obj_ids) if target_obj_ids is not None else None
        captured_at = _now_utc(now).isoformat()
        snapshots: dict[str, dict[str, Any]] = {}

        for meta in objects:
            if target_set is not None and meta.obj_id not in target_set:
                continue
            try:
                table = self._parquet_store.read_arrow_table(meta)
            except FailClosedError as exc:
                if exc.code == "PARQUET_OBJECT_NOT_FOUND":
                    continue
                raise

            total_rows = max(meta.row_count, table.num_rows)
            columns = list(table.schema.names)
            sliced = table.slice(0, self._max_snapshot_rows)
            raw_rows: list[dict[str, Any]] = sliced.to_pylist()
            pii_lower = (
                {c.strip().lower() for c in pii_columns_by_obj.get(meta.obj_id, frozenset())}
                if pii_columns_by_obj
                else set()
            )
            truncated = total_rows > len(raw_rows)
            clean_rows: list[dict[str, Any]] = []
            for raw_row in raw_rows:
                clean_row: dict[str, Any] = {}
                for col in columns:
                    val = raw_row.get(col)
                    if col.lower() in pii_lower:
                        clean_row[col] = None if val is None else "***"
                    else:
                        serialized, was_clipped = _serialize_cell(
                            val, max_chars=self._max_snapshot_cell_chars
                        )
                        clean_row[col] = serialized
                        truncated = truncated or was_clipped
                clean_rows.append(clean_row)

            snapshots[meta.obj_id] = {
                "obj_id": meta.obj_id,
                "columns": columns,
                "rows": clean_rows,
                "total_rows": total_rows,
                "truncated": truncated,
                "captured_at": captured_at,
            }
        return snapshots

    def build_number_provenance(
        self,
        answer_text: str,
        objects: Sequence[DataObjectMeta],
        *,
        abs_tol: float = 0.02,
        rel_tol: float = 0.005,
    ) -> list[ProvenanceEntry]:
        """Compute 0-Token provenance entries using this store's configured ParquetStore."""
        if self._parquet_store is None:
            return []
        return extract_number_provenance(
            answer_text,
            objects,
            self._parquet_store,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )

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
        """Persist a DataObject lineage entry (PG or memory) for live Parquet resolution."""
        clean_sid = _strip_required(session_id, "session_id")
        clean_uid = _strip_required(user_id, "user_id")
        record = LineageRecord(
            meta=meta,
            session_id=clean_sid,
            user_id=clean_uid,
            status=status,
            stale_reason=stale_reason,
            expires_at=ensure_aware_datetime(expires_at),
        )
        if self._engine is None:
            self._data_objects[meta.obj_id] = record
            return record

        values: dict[str, Any] = {
            "obj_id": meta.obj_id,
            "session_id": record.session_id,
            "user_id": record.user_id,
            "source_kind": meta.source_kind,
            "upstream_ids": list(meta.upstream_ids),
            "filter_signature": meta.filter_signature,
            "parquet_uri": meta.parquet_uri,
            "columns_json": [col.model_dump(mode="json") for col in meta.columns],
            "row_count": meta.row_count,
            "status": record.status.value,
            "stale_reason": record.stale_reason,
            "created_at": ensure_aware_datetime(meta.created_at),
            "expires_at": record.expires_at,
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

    async def _lookup_data_object(self, obj_id: str, user_id: str) -> LineageRecord | None:
        if self._engine is None:
            direct = self._data_objects.get(obj_id)
            if direct is not None:
                return direct
            if self._lineage_manager is not None:
                for sess in self._chat_sessions.values():
                    if sess.user_id != user_id:
                        continue
                    for rec in await self._lineage_manager.list_session_objects(sess.session_id):
                        if rec.meta.obj_id == obj_id:
                            return rec
            return None

        stmt = select(data_objects).where(data_objects.c.obj_id == obj_id)
        async with self._engine.connect() as conn:
            row = (await conn.execute(stmt)).mappings().one_or_none()
        return _row_to_lineage(row) if row is not None else None

    async def _is_lineage_owned_by(self, record: LineageRecord, user_id: str) -> bool:
        if record.user_id:
            return record.user_id == user_id
        session = await self.get_chat_session(record.session_id, user_id=user_id)
        return session is not None

    async def _lookup_snapshot_for_user(
        self, obj_id: str, *, user_id: str, turn_id: str | None
    ) -> Mapping[str, Any] | None:
        if turn_id is not None:
            turn = await self.get_report_turn(turn_id, user_id=user_id)
            if turn is None:
                return None
            raw = turn.chart_snapshots_json.get(obj_id)
            return raw if isinstance(raw, Mapping) else None

        if self._engine is None:
            owned_turns = [t for t in self._chat_turns.values() if t.user_id == user_id]
            owned_turns.sort(key=lambda t: (-t.created_at.timestamp(), t.id))
            for turn in owned_turns:
                raw = turn.chart_snapshots_json.get(obj_id)
                if isinstance(raw, Mapping):
                    return raw
            return None

        stmt = (
            select(chat_turns.c.chart_snapshots_json)
            .where(
                chat_turns.c.user_id == user_id,
                chat_turns.c.chart_snapshots_json[obj_id].is_not(None),
            )
            .order_by(chat_turns.c.created_at.desc(), chat_turns.c.id.asc())
            .limit(1)
        )
        async with self._engine.connect() as conn:
            snaps = (await conn.execute(stmt)).scalar_one_or_none()
        if isinstance(snaps, Mapping):
            raw = snaps.get(obj_id)
            if isinstance(raw, Mapping):
                return raw
        return None

    async def read_object_rows(
        self,
        obj_id: str,
        *,
        user_id: str,
        turn_id: str | None = None,
        offset: int = 0,
        limit: int = 500,
        now: datetime | None = None,
    ) -> ObjectRowsPayload | None:
        """Read paginated rows for an owned object, falling back seamlessly to frozen snapshots."""
        clean_uid = _strip_required(user_id, "user_id")
        clean_obj = obj_id.strip()
        if not _OBJ_ID_RE.fullmatch(clean_obj):
            return None
        limit, offset = _validate_pagination(limit, offset)
        ref_now = _now_utc(now)

        lineage_rec = await self._lookup_data_object(clean_obj, clean_uid)
        if lineage_rec is not None:
            if not await self._is_lineage_owned_by(lineage_rec, clean_uid):
                return None
            is_live_eligible = (
                self._parquet_store is not None
                and lineage_rec.status is LineageStatus.ACTIVE
                and ensure_aware_datetime(lineage_rec.expires_at) > ref_now
            )
            if is_live_eligible and self._parquet_store is not None:
                try:
                    table = self._parquet_store.read_arrow_table(lineage_rec.meta)
                    total_rows = table.num_rows
                    columns = list(table.schema.names)
                    raw_page = (
                        [] if offset >= total_rows else table.slice(offset, limit).to_pylist()
                    )
                    page_rows = [
                        {col: _serialize_cell(row.get(col), max_chars=None)[0] for col in columns}
                        for row in raw_page
                    ]
                    return ObjectRowsPayload(
                        obj_id=clean_obj,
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

        snap = await self._lookup_snapshot_for_user(clean_obj, user_id=clean_uid, turn_id=turn_id)
        if snap is None:
            return None
        raw_rows = snap.get("rows")
        all_rows = [dict(r) for r in raw_rows] if isinstance(raw_rows, list) else []
        columns = [str(c) for c in (snap.get("columns") or ())]
        total_rows = int(snap.get("total_rows", len(all_rows)))
        captured_raw = snap.get("captured_at")
        captured_at: datetime | None = None
        if isinstance(captured_raw, datetime):
            captured_at = ensure_aware_datetime(captured_raw)
        elif isinstance(captured_raw, str) and captured_raw.strip():
            captured_at = ensure_aware_datetime(datetime.fromisoformat(captured_raw))
        truncated = bool(snap.get("truncated", total_rows > len(all_rows)))
        return ObjectRowsPayload(
            obj_id=clean_obj,
            columns=columns,
            rows=all_rows[offset : offset + limit],
            total_rows=total_rows,
            offset=offset,
            limit=limit,
            is_snapshot=True,
            snapshot_created_at=captured_at,
            truncated=truncated,
        )

    # ------------------------------------------------------------------
    # Read-Only Admin Queries (Audit Logs, Traces, Datasources, Semantic)
    # ------------------------------------------------------------------

    def add_memory_sql_audit_log(self, record: SqlAuditRecord) -> None:
        self._sql_audit_logs.append(record)

    def add_memory_audit_trace(self, record: AuditTraceRecord) -> None:
        self._audit_traces.append(record)

    def add_memory_datasource_summary(self, summary: DatasourceAssetSummary) -> None:
        self._datasources.append(summary)

    def add_memory_semantic_table_summary(self, summary: SemanticTableAssetSummary) -> None:
        self._semantic_tables.append(summary)

    async def list_sql_audit_logs(
        self,
        *,
        user_id: str | None = None,
        decision: Literal["allowed", "blocked", "error"] | None = None,
        trace_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SqlAuditRecord], int]:
        limit, offset = _validate_pagination(limit, offset)
        if self._engine is None:
            items = list(self._sql_audit_logs)
            if user_id:
                items = [x for x in items if x.user_id == user_id.strip()]
            if decision:
                items = [x for x in items if x.decision == decision]
            if trace_id:
                items = [x for x in items if x.trace_id == trace_id.strip()]
            items.sort(key=lambda x: (-x.created_at.timestamp(), x.id))
            return items[offset : offset + limit], len(items)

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
        limit, offset = _validate_pagination(limit, offset)
        if self._engine is None:
            items = list(self._audit_traces)
            if user_id:
                items = [x for x in items if x.user_id == user_id.strip()]
            if mode:
                items = [x for x in items if x.mode == mode.strip()]
            if status:
                items = [x for x in items if x.status == status.strip()]
            items.sort(key=lambda x: (-x.started_at.timestamp(), x.trace_id))
            return items[offset : offset + limit], len(items)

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

    async def list_datasources_summary(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[DatasourceAssetSummary], int]:
        """List read-only datasource summaries while strictly omitting encrypted_password."""
        limit, offset = _validate_pagination(limit, offset)
        if self._engine is None:
            items = sorted(self._datasources, key=lambda d: (d.name, d.id))
            return items[offset : offset + limit], len(items)

        count_stmt = select(func.count()).select_from(datasources)
        data_stmt = (
            select(
                datasources.c.id,
                datasources.c.name,
                datasources.c.dialect,
                datasources.c.host,
                datasources.c.port,
                datasources.c.username,
                datasources.c.database,
                datasources.c.connect_timeout_sec,
                datasources.c.query_timeout_sec,
                datasources.c.max_partitions,
                datasources.c.max_full_scan_rows,
                datasources.c.is_active,
                datasources.c.created_at,
                datasources.c.updated_at,
            )
            .order_by(datasources.c.name.asc(), datasources.c.id.asc())
            .limit(limit)
            .offset(offset)
        )
        async with self._engine.connect() as conn:
            total = int((await conn.execute(count_stmt)).scalar_one())
            rows = (await conn.execute(data_stmt)).mappings().all()
        return [_row_to_datasource_summary(r) for r in rows], total

    async def list_semantic_tables_summary(
        self,
        *,
        datasource_id: str | None = None,
        status: str | None = None,
        table_fqns: Collection[str] | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[SemanticTableAssetSummary], int]:
        limit, offset = _validate_pagination(limit, offset)
        fqn_set = (
            {f.strip().lower() for f in table_fqns if f.strip()} if table_fqns is not None else None
        )
        if fqn_set is not None and not fqn_set:
            return [], 0

        if self._engine is None:
            items = list(self._semantic_tables)
            if datasource_id:
                items = [t for t in items if t.datasource_id == datasource_id.strip()]
            if status:
                items = [t for t in items if t.status == status.strip()]
            if fqn_set is not None:
                items = [t for t in items if t.table_fqn.lower() in fqn_set]
            items.sort(key=lambda t: (t.table_fqn, t.id))
            return items[offset : offset + limit], len(items)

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

    # ------------------------------------------------------------------
    # Two-Tier Departments, Invitations & Department Table Ceilings
    # ------------------------------------------------------------------

    @staticmethod
    def _derive_dept_key(display_name: str, explicit_key: str | None = None) -> str:
        if explicit_key is not None and explicit_key.strip():
            norm = explicit_key.strip().lower()
            if not _DEPT_KEY_RE.fullmatch(norm):
                raise ValueError(
                    "dept_key must start with a-z/0-9 and contain only a-z, 0-9, '-' or '_'."
                )
            return norm
        slug = re.sub(r"[^a-z0-9_-]+", "-", display_name.strip().lower()).strip("-_")
        if slug and _DEPT_KEY_RE.fullmatch(slug[:48]):
            return slug[:48]
        return f"dept_{secrets.token_hex(4)}"

    async def create_department(
        self,
        *,
        display_name: str,
        created_by: str,
        dept_key: str | None = None,
        description: str = "",
        add_creator_as_owner: bool = True,
        activate_for_creator: bool = True,
        now: datetime | None = None,
    ) -> DepartmentRecord:
        clean_name = _strip_required(display_name, "display_name")
        clean_creator = _strip_required(created_by, "created_by")
        clean_desc = description.strip()
        ref_now = _now_utc(now)
        key = self._derive_dept_key(clean_name, dept_key)

        if self._engine is None:
            if key in self._department_id_by_key:
                if dept_key is not None and dept_key.strip():
                    raise FailClosedError(
                        "DEPARTMENT_KEY_EXISTS",
                        f"Department key '{key}' already exists.",
                    )
                key = f"{key[:48]}-{secrets.token_hex(3)}"
            rec = DepartmentRecord(
                id=key,
                dept_key=key,
                display_name=clean_name,
                description=clean_desc,
                created_by=clean_creator,
                created_at=ref_now,
                updated_at=ref_now,
            )
            self._departments[rec.id] = rec
            self._department_id_by_key[rec.dept_key] = rec.id
            if add_creator_as_owner and clean_creator in self._users:
                self._department_members[(rec.id, clean_creator)] = ("owner", ref_now)
                if activate_for_creator:
                    self._users[clean_creator] = self._users[clean_creator].model_copy(
                        update={"dept_id": rec.id, "updated_at": ref_now}
                    )
            return rec

        try:
            async with self._engine.begin() as conn:
                existing = (
                    await conn.execute(
                        select(departments.c.id).where(departments.c.dept_key == key)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    if dept_key is not None and dept_key.strip():
                        raise FailClosedError(
                            "DEPARTMENT_KEY_EXISTS",
                            f"Department key '{key}' already exists.",
                        )
                    key = f"{key[:48]}-{secrets.token_hex(3)}"
                row = (
                    (
                        await conn.execute(
                            insert(departments)
                            .values(
                                id=key,
                                dept_key=key,
                                display_name=clean_name,
                                description=clean_desc,
                                created_by=clean_creator,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(departments)
                        )
                    )
                    .mappings()
                    .one()
                )
                rec_pg = _row_to_department(row)
                if add_creator_as_owner:
                    user_exists = (
                        await conn.execute(select(users.c.id).where(users.c.id == clean_creator))
                    ).scalar_one_or_none()
                    if user_exists is not None:
                        await conn.execute(
                            pg_insert(department_members)
                            .values(
                                dept_id=rec_pg.id,
                                user_id=clean_creator,
                                member_role="owner",
                                joined_at=ref_now,
                            )
                            .on_conflict_do_nothing(
                                index_elements=[
                                    department_members.c.dept_id,
                                    department_members.c.user_id,
                                ]
                            )
                        )
                        if activate_for_creator:
                            await conn.execute(
                                update(users)
                                .where(users.c.id == clean_creator)
                                .values(dept_id=rec_pg.id, updated_at=ref_now)
                            )
        except IntegrityError as exc:
            raise FailClosedError(
                "DEPARTMENT_KEY_EXISTS",
                f"Department key '{key}' already exists.",
            ) from exc
        return rec_pg

    async def get_department(self, dept_id: str) -> DepartmentRecord | None:
        clean_id = _strip_required(dept_id, "dept_id")
        if self._engine is None:
            return self._departments.get(clean_id)
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(select(departments).where(departments.c.id == clean_id)))
                .mappings()
                .one_or_none()
            )
        return _row_to_department(row) if row is not None else None

    async def list_all_departments(self) -> list[DepartmentRecord]:
        if self._engine is None:
            return sorted(self._departments.values(), key=lambda d: d.dept_key)
        async with self._engine.connect() as conn:
            rows = (
                (await conn.execute(select(departments).order_by(departments.c.dept_key.asc())))
                .mappings()
                .all()
            )
        return [_row_to_department(r) for r in rows]

    async def list_user_departments(self, user_id: str) -> list[DepartmentMembershipSummary]:
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            out: list[DepartmentMembershipSummary] = []
            for (did, uid), (mrole, joined_at) in self._department_members.items():
                if uid != clean_uid or did not in self._departments:
                    continue
                dept = self._departments[did]
                out.append(
                    DepartmentMembershipSummary(
                        dept_id=dept.id,
                        dept_key=dept.dept_key,
                        display_name=dept.display_name,
                        description=dept.description,
                        member_role=mrole,
                        joined_at=joined_at,
                    )
                )
            out.sort(key=lambda item: item.dept_key)
            return out
        stmt = (
            select(
                departments.c.id,
                departments.c.dept_key,
                departments.c.display_name,
                departments.c.description,
                department_members.c.member_role,
                department_members.c.joined_at,
            )
            .join(department_members, departments.c.id == department_members.c.dept_id)
            .where(department_members.c.user_id == clean_uid)
            .order_by(departments.c.dept_key.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
        return [
            DepartmentMembershipSummary(
                dept_id=str(r["id"]),
                dept_key=str(r["dept_key"]),
                display_name=str(r["display_name"]),
                description=str(r["description"] or ""),
                member_role=r["member_role"],
                joined_at=r["joined_at"],
            )
            for r in rows
        ]

    async def get_department_membership(
        self, dept_id: str, user_id: str
    ) -> DepartmentMemberRole | None:
        clean_did = _strip_required(dept_id, "dept_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            entry = self._department_members.get((clean_did, clean_uid))
            return entry[0] if entry is not None else None
        async with self._engine.connect() as conn:
            val = (
                await conn.execute(
                    select(department_members.c.member_role).where(
                        and_(
                            department_members.c.dept_id == clean_did,
                            department_members.c.user_id == clean_uid,
                        )
                    )
                )
            ).scalar_one_or_none()
        return val  # type: ignore[return-value]

    async def switch_active_department(
        self, user_id: str, dept_id: str, *, now: datetime | None = None
    ) -> UserRecord:
        clean_uid = _strip_required(user_id, "user_id")
        clean_did = _strip_required(dept_id, "dept_id")
        ref_now = _now_utc(now)
        role = await self.get_department_membership(clean_did, clean_uid)
        if role is None:
            raise FailClosedError(
                "DEPARTMENT_ACCESS_DENIED",
                f"User does not belong to department '{clean_did}'.",
            )
        if self._engine is None:
            existing = self._users.get(clean_uid)
            if existing is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            updated = existing.model_copy(update={"dept_id": clean_did, "updated_at": ref_now})
            self._users[clean_uid] = updated
            return updated
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(users)
                        .where(users.c.id == clean_uid)
                        .values(dept_id=clean_did, updated_at=ref_now)
                        .returning(users)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
        return _row_to_user(row)

    async def create_invitation(
        self,
        dept_id: str,
        *,
        created_by: str,
        max_uses: int | None = None,
        expires_in_hours: int | None = 168,
        now: datetime | None = None,
    ) -> DepartmentInvitationRecord:
        clean_did = _strip_required(dept_id, "dept_id")
        if max_uses is not None and max_uses < 1:
            raise ValueError("max_uses must be >= 1.")
        if expires_in_hours is not None and expires_in_hours < 1:
            raise ValueError("expires_in_hours must be >= 1.")
        dept = await self.get_department(clean_did)
        if dept is None:
            raise RecoverableToolError(
                "DEPARTMENT_NOT_FOUND", f"Department '{clean_did}' does not exist."
            )
        ref_now = _now_utc(now)
        expires_at = (
            ref_now + timedelta(hours=expires_in_hours) if expires_in_hours is not None else None
        )
        inv_id = str(uuid.uuid4())
        code = f"dp-{secrets.token_urlsafe(12)}"
        rec = DepartmentInvitationRecord(
            id=inv_id,
            dept_id=clean_did,
            code=code,
            created_by=created_by.strip(),
            max_uses=max_uses,
            used_count=0,
            expires_at=expires_at,
            revoked_at=None,
            created_at=ref_now,
        )
        if self._engine is None:
            self._department_invitations[inv_id] = rec
            return rec
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        insert(department_invitations)
                        .values(
                            id=rec.id,
                            dept_id=rec.dept_id,
                            code=rec.code,
                            created_by=rec.created_by,
                            max_uses=rec.max_uses,
                            used_count=0,
                            expires_at=rec.expires_at,
                            revoked_at=None,
                            created_at=rec.created_at,
                        )
                        .returning(department_invitations)
                    )
                )
                .mappings()
                .one()
            )
        return _row_to_invitation(row)

    async def list_invitations(self, dept_id: str) -> list[DepartmentInvitationRecord]:
        clean_did = _strip_required(dept_id, "dept_id")
        if self._engine is None:
            items = [i for i in self._department_invitations.values() if i.dept_id == clean_did]
            items.sort(key=lambda i: i.created_at, reverse=True)
            return items
        async with self._engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(department_invitations)
                        .where(department_invitations.c.dept_id == clean_did)
                        .order_by(department_invitations.c.created_at.desc())
                    )
                )
                .mappings()
                .all()
            )
        return [_row_to_invitation(r) for r in rows]

    async def revoke_invitation(
        self, dept_id: str, invitation_id: str, *, now: datetime | None = None
    ) -> DepartmentInvitationRecord:
        clean_did = _strip_required(dept_id, "dept_id")
        clean_iid = _strip_required(invitation_id, "invitation_id")
        ref_now = _now_utc(now)
        if self._engine is None:
            inv = self._department_invitations.get(clean_iid)
            if inv is None or inv.dept_id != clean_did:
                raise RecoverableToolError(
                    "INVITATION_NOT_FOUND", f"Invitation '{clean_iid}' does not exist."
                )
            updated = inv.model_copy(update={"revoked_at": inv.revoked_at or ref_now})
            self._department_invitations[clean_iid] = updated
            return updated
        async with self._engine.begin() as conn:
            row = (
                (
                    await conn.execute(
                        update(department_invitations)
                        .where(
                            and_(
                                department_invitations.c.id == clean_iid,
                                department_invitations.c.dept_id == clean_did,
                            )
                        )
                        .values(
                            revoked_at=func.coalesce(department_invitations.c.revoked_at, ref_now)
                        )
                        .returning(department_invitations)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RecoverableToolError(
                    "INVITATION_NOT_FOUND", f"Invitation '{clean_iid}' does not exist."
                )
        return _row_to_invitation(row)

    def _consume_invitation_mem(self, code: str, ref_now: datetime) -> DepartmentInvitationRecord:
        clean_code = code.strip()
        inv = next(
            (item for item in self._department_invitations.values() if item.code == clean_code),
            None,
        )
        if inv is None or inv.revoked_at is not None:
            raise FailClosedError(
                "INVALID_OR_EXPIRED_INVITATION", "邀请码无效、已过期或已达使用上限。"
            )
        if inv.expires_at is not None and inv.expires_at <= ref_now:
            raise FailClosedError(
                "INVALID_OR_EXPIRED_INVITATION", "邀请码无效、已过期或已达使用上限。"
            )
        if inv.max_uses is not None and inv.used_count >= inv.max_uses:
            raise FailClosedError(
                "INVALID_OR_EXPIRED_INVITATION", "邀请码无效、已过期或已达使用上限。"
            )
        updated = inv.model_copy(update={"used_count": inv.used_count + 1})
        self._department_invitations[inv.id] = updated
        return updated

    async def _consume_invitation_pg(
        self, conn: AsyncConnection, code: str, ref_now: datetime
    ) -> DepartmentInvitationRecord:
        clean_code = code.strip()
        row = (
            (
                await conn.execute(
                    update(department_invitations)
                    .where(
                        and_(
                            department_invitations.c.code == clean_code,
                            department_invitations.c.revoked_at.is_(None),
                            or_(
                                department_invitations.c.expires_at.is_(None),
                                department_invitations.c.expires_at > ref_now,
                            ),
                            or_(
                                department_invitations.c.max_uses.is_(None),
                                department_invitations.c.used_count
                                < department_invitations.c.max_uses,
                            ),
                        )
                    )
                    .values(used_count=department_invitations.c.used_count + 1)
                    .returning(department_invitations)
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise FailClosedError(
                "INVALID_OR_EXPIRED_INVITATION", "邀请码无效、已过期或已达使用上限。"
            )
        return _row_to_invitation(row)

    async def join_department_by_code(
        self, user_id: str, code: str, *, now: datetime | None = None
    ) -> DepartmentRecord:
        clean_uid = _strip_required(user_id, "user_id")
        clean_code = code.strip()
        if not clean_code:
            raise FailClosedError(
                "INVALID_OR_EXPIRED_INVITATION", "邀请码无效、已过期或已达使用上限。"
            )
        ref_now = _now_utc(now)
        if self._engine is None:
            existing_user = self._users.get(clean_uid)
            if existing_user is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            inv = self._consume_invitation_mem(clean_code, ref_now)
            if (inv.dept_id, clean_uid) not in self._department_members:
                self._department_members[(inv.dept_id, clean_uid)] = ("member", ref_now)
            self._users[clean_uid] = existing_user.model_copy(
                update={"dept_id": inv.dept_id, "updated_at": ref_now}
            )
            dept = self._departments.get(inv.dept_id)
            if dept is None:
                raise RecoverableToolError(
                    "DEPARTMENT_NOT_FOUND", f"Department '{inv.dept_id}' does not exist."
                )
            return dept

        async with self._engine.begin() as conn:
            user_exists = (
                await conn.execute(select(users.c.id).where(users.c.id == clean_uid))
            ).scalar_one_or_none()
            if user_exists is None:
                raise RecoverableToolError("USER_NOT_FOUND", f"User '{clean_uid}' does not exist.")
            inv_pg = await self._consume_invitation_pg(conn, clean_code, ref_now)
            await conn.execute(
                pg_insert(department_members)
                .values(
                    dept_id=inv_pg.dept_id,
                    user_id=clean_uid,
                    member_role="member",
                    joined_at=ref_now,
                )
                .on_conflict_do_nothing(
                    index_elements=[
                        department_members.c.dept_id,
                        department_members.c.user_id,
                    ]
                )
            )
            await conn.execute(
                update(users)
                .where(users.c.id == clean_uid)
                .values(dept_id=inv_pg.dept_id, updated_at=ref_now)
            )
            dept_row = (
                (await conn.execute(select(departments).where(departments.c.id == inv_pg.dept_id)))
                .mappings()
                .one()
            )
        return _row_to_department(dept_row)

    async def register_user_with_optional_invite(
        self,
        *,
        email: str,
        display_name: str,
        password_hash: str,
        invite_code: str = "",
        requested_dept: str = "",
        apply_reason: str = "",
        now: datetime | None = None,
    ) -> UserRecord:
        """Atomically register an active zero-grant user and optionally join via invite code."""
        clean_email = normalize_email(email)
        clean_name = _strip_required(display_name, "display_name")
        clean_hash = _strip_required(password_hash, "password_hash")
        clean_code = invite_code.strip()
        ref_now = _now_utc(now)
        uid = str(uuid.uuid4())

        if self._engine is None:
            async with self._mem_setup_lock:
                if not self._users:
                    raise FailClosedError(
                        "SETUP_REQUIRED",
                        "Initial administrator setup must complete before user registration.",
                    )
                if clean_email in self._user_id_by_email:
                    raise FailClosedError(
                        "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
                    )
                joined_dept_id = ""
                if clean_code:
                    inv = self._consume_invitation_mem(clean_code, ref_now)
                    joined_dept_id = inv.dept_id
                record = UserRecord(
                    id=uid,
                    email=clean_email,
                    display_name=clean_name,
                    dept_id=joined_dept_id,
                    requested_dept=requested_dept.strip() or joined_dept_id,
                    apply_reason=apply_reason.strip(),
                    is_admin=False,
                    status="active",
                    approved_by="self_registered",
                    approved_at=ref_now,
                    created_at=ref_now,
                    updated_at=ref_now,
                )
                self._users[uid] = record
                self._user_passwords[uid] = clean_hash
                self._user_id_by_email[clean_email] = uid
                if joined_dept_id:
                    self._department_members[(joined_dept_id, uid)] = ("member", ref_now)
                return record

        try:
            async with self._engine.begin() as conn:
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _SETUP_ADVISORY_LOCK_KEY},
                )
                user_count = int(
                    (await conn.execute(select(func.count()).select_from(users))).scalar_one()
                )
                if user_count == 0:
                    raise FailClosedError(
                        "SETUP_REQUIRED",
                        "Initial administrator setup must complete before user registration.",
                    )
                joined_dept_pg = ""
                if clean_code:
                    inv_pg = await self._consume_invitation_pg(conn, clean_code, ref_now)
                    joined_dept_pg = inv_pg.dept_id
                user_row = (
                    (
                        await conn.execute(
                            insert(users)
                            .values(
                                id=uid,
                                email=clean_email,
                                display_name=clean_name,
                                password_hash=clean_hash,
                                dept_id=joined_dept_pg,
                                requested_dept=requested_dept.strip() or joined_dept_pg,
                                apply_reason=apply_reason.strip(),
                                is_admin=False,
                                status="active",
                                approved_by="self_registered",
                                approved_at=ref_now,
                                created_at=ref_now,
                                updated_at=ref_now,
                            )
                            .returning(users)
                        )
                    )
                    .mappings()
                    .one()
                )
                if joined_dept_pg:
                    await conn.execute(
                        insert(department_members).values(
                            dept_id=joined_dept_pg,
                            user_id=uid,
                            member_role="member",
                            joined_at=ref_now,
                        )
                    )
        except IntegrityError as exc:
            raise FailClosedError(
                "EMAIL_ALREADY_EXISTS", f"Email '{clean_email}' is already registered."
            ) from exc
        return _row_to_user(user_row)

    async def list_department_members(
        self, dept_id: str, *, only_dept_roles: bool = False
    ) -> list[DepartmentMemberDetail]:
        clean_did = _strip_required(dept_id, "dept_id")
        if self._engine is None:
            details: list[DepartmentMemberDetail] = []
            for (did, uid), (mrole, joined_at) in self._department_members.items():
                if did != clean_did or uid not in self._users:
                    continue
                user = self._users[uid]
                user_roles_list = await self.get_user_roles(uid)
                if only_dept_roles:
                    user_roles_list = [r for r in user_roles_list if r.dept_id == clean_did]
                details.append(
                    DepartmentMemberDetail(
                        dept_id=clean_did,
                        user_id=user.id,
                        email=user.email,
                        display_name=user.display_name,
                        is_admin=user.is_admin,
                        status=user.status,
                        member_role=mrole,
                        joined_at=joined_at,
                        role_ids=[r.id for r in user_roles_list],
                        roles=[r.role_key for r in user_roles_list],
                    )
                )
            details.sort(key=lambda item: (item.member_role != "owner", item.email))
            return details

        stmt = (
            select(
                department_members.c.dept_id,
                department_members.c.member_role,
                department_members.c.joined_at,
                users.c.id.label("user_id"),
                users.c.email,
                users.c.display_name,
                users.c.is_admin,
                users.c.status,
            )
            .join(users, department_members.c.user_id == users.c.id)
            .where(department_members.c.dept_id == clean_did)
            .order_by(users.c.email.asc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(stmt)).mappings().all()
            uids = [str(r["user_id"]) for r in rows]
            roles_by_user: dict[str, list[RoleRecord]] = {u: [] for u in uids}
            if uids:
                ur_stmt = (
                    select(user_roles.c.user_id, roles)
                    .join(roles, user_roles.c.role_id == roles.c.id)
                    .where(user_roles.c.user_id.in_(uids))
                    .order_by(roles.c.role_key.asc())
                )
                if only_dept_roles:
                    ur_stmt = ur_stmt.where(roles.c.dept_id == clean_did)
                ur_rows = (await conn.execute(ur_stmt)).mappings().all()
                for rrow in ur_rows:
                    roles_by_user[str(rrow["user_id"])].append(_row_to_role(rrow))
        return [
            DepartmentMemberDetail(
                dept_id=str(r["dept_id"]),
                user_id=str(r["user_id"]),
                email=str(r["email"]),
                display_name=str(r["display_name"]),
                is_admin=bool(r["is_admin"]),
                status=r["status"],
                member_role=r["member_role"],
                joined_at=r["joined_at"],
                role_ids=[rl.id for rl in roles_by_user.get(str(r["user_id"]), ())],
                roles=[rl.role_key for rl in roles_by_user.get(str(r["user_id"]), ())],
            )
            for r in rows
        ]

    async def update_department_member_role(
        self, dept_id: str, user_id: str, member_role: DepartmentMemberRole
    ) -> None:
        clean_did = _strip_required(dept_id, "dept_id")
        clean_uid = _strip_required(user_id, "user_id")
        if self._engine is None:
            entry = self._department_members.get((clean_did, clean_uid))
            if entry is None:
                raise RecoverableToolError(
                    "DEPARTMENT_MEMBER_NOT_FOUND", "Target user is not a member of this department."
                )
            if entry[0] == "owner" and member_role != "owner":
                owners = [
                    uid
                    for (did, uid), (mrole, _) in self._department_members.items()
                    if did == clean_did and mrole == "owner"
                ]
                if len(owners) <= 1:
                    raise FailClosedError(
                        "LAST_DEPARTMENT_OWNER",
                        "Cannot demote the last owner of a department.",
                    )
            self._department_members[(clean_did, clean_uid)] = (member_role, entry[1])
            return

        async with self._engine.begin() as conn:
            # Serialize owner count mutations per department to prevent concurrent last-owner loss.
            await conn.execute(
                select(departments.c.id).where(departments.c.id == clean_did).with_for_update()
            )
            cur_role = (
                await conn.execute(
                    select(department_members.c.member_role).where(
                        and_(
                            department_members.c.dept_id == clean_did,
                            department_members.c.user_id == clean_uid,
                        )
                    )
                )
            ).scalar_one_or_none()
            if cur_role is None:
                raise RecoverableToolError(
                    "DEPARTMENT_MEMBER_NOT_FOUND", "Target user is not a member of this department."
                )
            if cur_role == "owner" and member_role != "owner":
                owner_count = int(
                    (
                        await conn.execute(
                            select(func.count())
                            .select_from(department_members)
                            .where(
                                and_(
                                    department_members.c.dept_id == clean_did,
                                    department_members.c.member_role == "owner",
                                )
                            )
                        )
                    ).scalar_one()
                )
                if owner_count <= 1:
                    raise FailClosedError(
                        "LAST_DEPARTMENT_OWNER",
                        "Cannot demote the last owner of a department.",
                    )
            await conn.execute(
                update(department_members)
                .where(
                    and_(
                        department_members.c.dept_id == clean_did,
                        department_members.c.user_id == clean_uid,
                    )
                )
                .values(member_role=member_role)
            )

    async def remove_department_member(
        self, dept_id: str, user_id: str, *, now: datetime | None = None
    ) -> None:
        clean_did = _strip_required(dept_id, "dept_id")
        clean_uid = _strip_required(user_id, "user_id")
        ref_now = _now_utc(now)
        if self._engine is None:
            entry = self._department_members.get((clean_did, clean_uid))
            if entry is None:
                raise RecoverableToolError(
                    "DEPARTMENT_MEMBER_NOT_FOUND", "Target user is not a member of this department."
                )
            if entry[0] == "owner":
                owners = [
                    uid
                    for (did, uid), (mrole, _) in self._department_members.items()
                    if did == clean_did and mrole == "owner"
                ]
                if len(owners) <= 1:
                    raise FailClosedError(
                        "LAST_DEPARTMENT_OWNER",
                        "Cannot remove the last owner of a department.",
                    )
            del self._department_members[(clean_did, clean_uid)]
            # Strip department-scoped roles belonging to this department.
            remaining_rids = [
                rid
                for rid in self._user_roles.get(clean_uid, ())
                if rid in self._roles and self._roles[rid].dept_id != clean_did
            ]
            self._user_roles[clean_uid] = remaining_rids
            user = self._users.get(clean_uid)
            if user is not None and user.dept_id == clean_did:
                next_dept = next(
                    (did for (did, uid) in self._department_members if uid == clean_uid), ""
                )
                self._users[clean_uid] = user.model_copy(
                    update={"dept_id": next_dept, "updated_at": ref_now}
                )
            return

        async with self._engine.begin() as conn:
            # Serialize owner count mutations per department to prevent concurrent last-owner loss.
            await conn.execute(
                select(departments.c.id).where(departments.c.id == clean_did).with_for_update()
            )
            cur_role = (
                await conn.execute(
                    select(department_members.c.member_role).where(
                        and_(
                            department_members.c.dept_id == clean_did,
                            department_members.c.user_id == clean_uid,
                        )
                    )
                )
            ).scalar_one_or_none()
            if cur_role is None:
                raise RecoverableToolError(
                    "DEPARTMENT_MEMBER_NOT_FOUND", "Target user is not a member of this department."
                )
            if cur_role == "owner":
                owner_count = int(
                    (
                        await conn.execute(
                            select(func.count())
                            .select_from(department_members)
                            .where(
                                and_(
                                    department_members.c.dept_id == clean_did,
                                    department_members.c.member_role == "owner",
                                )
                            )
                        )
                    ).scalar_one()
                )
                if owner_count <= 1:
                    raise FailClosedError(
                        "LAST_DEPARTMENT_OWNER",
                        "Cannot remove the last owner of a department.",
                    )
            await conn.execute(
                delete(department_members).where(
                    and_(
                        department_members.c.dept_id == clean_did,
                        department_members.c.user_id == clean_uid,
                    )
                )
            )
            dept_role_ids = list(
                (await conn.execute(select(roles.c.id).where(roles.c.dept_id == clean_did)))
                .scalars()
                .all()
            )
            if dept_role_ids:
                await conn.execute(
                    delete(user_roles).where(
                        and_(
                            user_roles.c.user_id == clean_uid,
                            user_roles.c.role_id.in_(dept_role_ids),
                        )
                    )
                )
            next_dept_pg = (
                await conn.execute(
                    select(department_members.c.dept_id)
                    .where(department_members.c.user_id == clean_uid)
                    .limit(1)
                )
            ).scalar_one_or_none()
            await conn.execute(
                update(users)
                .where(and_(users.c.id == clean_uid, users.c.dept_id == clean_did))
                .values(dept_id=str(next_dept_pg or ""), updated_at=ref_now)
            )

    async def get_department_table_grants(self, dept_id: str) -> list[DepartmentTableGrantRecord]:
        clean_did = _strip_required(dept_id, "dept_id")
        if self._engine is None:
            return list(self._department_table_grants.get(clean_did, ()))
        async with self._engine.connect() as conn:
            rows = (
                (
                    await conn.execute(
                        select(department_table_grants)
                        .where(department_table_grants.c.dept_id == clean_did)
                        .order_by(department_table_grants.c.table_fqn.asc())
                    )
                )
                .mappings()
                .all()
            )
        return [_row_to_dept_table_grant(r) for r in rows]

    async def set_department_table_grants(
        self,
        dept_id: str,
        grants: Sequence[DepartmentTableGrantRecord],
        *,
        now: datetime | None = None,
    ) -> list[DepartmentTableGrantRecord]:
        clean_did = _strip_required(dept_id, "dept_id")
        dept = await self.get_department(clean_did)
        if dept is None:
            raise RecoverableToolError(
                "DEPARTMENT_NOT_FOUND", f"Department '{clean_did}' does not exist."
            )
        ref_now = _now_utc(now)
        deduped = {g.table_fqn: g for g in grants}
        if self._engine is None:
            stored = [
                deduped[tbl].model_copy(
                    update={
                        "id": deduped[tbl].id or str(uuid.uuid4()),
                        "dept_id": clean_did,
                        "created_at": deduped[tbl].created_at or ref_now,
                        "updated_at": ref_now,
                    }
                )
                for tbl in sorted(deduped)
            ]
            self._department_table_grants[clean_did] = stored
            return stored

        async with self._engine.begin() as conn:
            await conn.execute(
                delete(department_table_grants).where(
                    department_table_grants.c.dept_id == clean_did
                )
            )
            for tbl in sorted(deduped):
                item = deduped[tbl]
                await conn.execute(
                    insert(department_table_grants).values(
                        id=item.id or str(uuid.uuid4()),
                        dept_id=clean_did,
                        table_fqn=item.table_fqn,
                        allowed_columns=list(item.allowed_columns),
                        pii_columns=list(item.pii_columns),
                        allow_all_columns=item.allow_all_columns,
                        created_at=ref_now,
                        updated_at=ref_now,
                    )
                )
        return await self.get_department_table_grants(clean_did)


__all__ = [
    "ChatSessionRecord",
    "ChatTurnRecord",
    "DatasourceAssetSummary",
    "DemoAccountHint",
    "DepartmentInvitationRecord",
    "DepartmentMemberDetail",
    "DepartmentMembershipSummary",
    "DepartmentRecord",
    "ObjectRowsPayload",
    "ProvenanceEntry",
    "ReportSummaryRecord",
    "RoleWithGrants",
    "SemanticTableAssetSummary",
    "UserSessionRecord",
    "WorkbenchStore",
    "extract_number_provenance",
]
