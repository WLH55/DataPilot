"""Zero-framework cross-phase shared contracts for DataPilot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

Additivity = Literal["additive", "semi_additive", "non_additive"]
ColumnSourceKind = Literal["metric", "column", "derived"]
ColumnValueType = Literal["temporal", "numeric", "categorical", "boolean"]
ColumnSemanticRole = Literal["temporal", "dimension", "measure", "id"]
DataObjectSourceKind = Literal["warehouse", "duckdb"]
GuardrailLane = Literal["green", "yellow"]
ChatRole = Literal["system", "user", "assistant", "tool"]
AgentEventKind = Literal["thinking", "tool_start", "tool_result", "report_block", "final", "error"]
SessionStatus = Literal["active", "waiting_user", "completed", "failed"]

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")

__all__ = [
    "Additivity",
    "AgentEvent",
    "AgentEventKind",
    "ChatMessage",
    "ChatRole",
    "ChatToolCall",
    "ColumnDisplayMeta",
    "ColumnSemanticRole",
    "ColumnSourceKind",
    "ColumnValueType",
    "DataObjectMeta",
    "DataObjectSourceKind",
    "GuardrailLane",
    "SHANGHAI_TZ",
    "SessionDetail",
    "SessionState",
    "SessionStatus",
    "SessionStore",
    "SessionTurnRecord",
    "check_object_invalidation_reason",
]


@dataclass(frozen=True, slots=True)
class ColumnDisplayMeta:
    """Front-of-house display descriptor for one output column."""

    key: str
    display_name: str
    source_kind: ColumnSourceKind
    lane: GuardrailLane
    unit: str | None = None
    metric_code: str | None = None
    table_ref: str | None = None
    column_name: str | None = None
    is_masked: bool = False
    has_value_anchors: bool = False
    additivity: Additivity | None = None
    value_type: ColumnValueType | None = None
    semantic_role: ColumnSemanticRole | None = None


@dataclass(frozen=True, slots=True)
class DataObjectMeta:
    """Lightweight manifest describing one materialized query result object."""

    obj_id: str
    sql: str
    columns: tuple[ColumnDisplayMeta, ...]
    row_count: int
    lane: GuardrailLane = "green"
    yellow_reasons: tuple[str, ...] = ()
    parquet_uri: str | None = None
    parent_obj_ids: tuple[str, ...] = ()
    referenced_tables: tuple[str, ...] = ()
    domain_code: str | None = None
    source_kind: DataObjectSourceKind = "warehouse"
    is_truncated: bool = False
    datasource_code: str | None = None
    watermark_snapshot: Mapping[str, str] = field(default_factory=dict)
    access_scope_hash: str | None = None
    created_at: datetime | None = None
    expires_at: datetime | None = None
    invalidated_at: datetime | None = None


def check_object_invalidation_reason(
    meta: DataObjectMeta,
    *,
    current_watermarks: Mapping[str, str | None],
    now_utc: datetime | None = None,
) -> str | None:
    """Return a deterministic invalidation reason if meta expired, rolled day, or drifted."""
    if meta.invalidated_at is not None:
        return "already_invalidated"
    now = now_utc if now_utc is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    if meta.expires_at is not None:
        exp_dt = meta.expires_at if meta.expires_at.tzinfo else meta.expires_at.replace(tzinfo=UTC)
        if now >= exp_dt:
            return "ttl_expired"

    if meta.created_at is not None:
        created_dt = (
            meta.created_at if meta.created_at.tzinfo else meta.created_at.replace(tzinfo=UTC)
        )
        if created_dt.astimezone(SHANGHAI_TZ).date() != now.astimezone(SHANGHAI_TZ).date():
            return "natural_day_rollover"

    tracked_refs = set(meta.watermark_snapshot.keys()) | set(meta.referenced_tables)
    for ref in sorted(tracked_refs):
        if ref not in current_watermarks:
            continue
        recorded = (meta.watermark_snapshot.get(ref) or "").strip()
        live = (current_watermarks.get(ref) or "").strip()
        if recorded != live:
            return f"watermark_changed:{ref}"

    return None


@dataclass(frozen=True, slots=True)
class ChatToolCall:
    """Single normalized tool call emitted by an assistant turn."""

    id: str
    name: str
    arguments: str
    extra_content: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ChatMessage:
    """Canonical LLM conversation turn stored in SessionStore."""

    role: ChatRole
    content: str | None = None
    tool_calls: tuple[ChatToolCall, ...] = ()
    tool_call_id: str | None = None
    name: str | None = None
    reasoning_content: str | None = None
    extra_content: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """Structured execution progress event emitted to terminal, SSE, or eval trace."""

    kind: AgentEventKind
    step: int = 0
    message: str = ""
    tool_name: str | None = None
    tool_call_id: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionTurnRecord:
    """Lossless append-only record of one completed user/assistant turn."""

    turn_index: int
    user_question: str
    assistant_answer: str
    grounding_severity: str = "pass"
    produced_obj_ids: tuple[str, ...] = ()
    tool_trace: tuple[Mapping[str, Any], ...] = ()
    token_usage: Mapping[str, int] = field(default_factory=dict)
    created_at: datetime | None = None
    report_blocks: tuple[Mapping[str, Any], ...] = ()
    frozen_objects: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionDetail:
    """Read-only inspection snapshot of a session, its raw turns, and object lineage."""

    session_id: str
    actor: str
    domain_code: str | None
    status: SessionStatus
    version: int
    access_scope_hash: str | None
    visible_table_refs: tuple[str, ...]
    compression_summary: str | None
    created_at: datetime | None
    updated_at: datetime | None
    turns: tuple[SessionTurnRecord, ...] = ()
    data_objects: tuple[DataObjectMeta, ...] = ()


@dataclass(slots=True)
class SessionState:
    """Persisted or in-memory state for a multi-turn or pausable Agent session."""

    session_id: str
    messages: list[ChatMessage] = field(default_factory=list)
    data_objects: list[DataObjectMeta] = field(default_factory=list)
    status: SessionStatus = "active"
    pending_tool_call_id: str | None = None
    actor: str = "default"
    domain_code: str | None = None
    version: int = 0
    access_scope_hash: str | None = None
    visible_table_refs: list[str] = field(default_factory=list)
    compression_summary: str | None = None
    turn_count: int = 0
    pending_turn: SessionTurnRecord | None = None


@runtime_checkable
class SessionStore(Protocol):
    """Minimal async session persistence protocol (in-memory in Spec A, PG in Spec B/D)."""

    async def load(self, session_id: str) -> SessionState | None:
        """Load an existing session state by ID, or None if absent."""

    async def save(self, state: SessionState) -> None:
        """Persist or update a session state."""
