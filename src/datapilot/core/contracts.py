"""Zero-framework cross-phase shared contracts for DataPilot."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast, runtime_checkable
from zoneinfo import ZoneInfo

Additivity = Literal["additive", "semi_additive", "non_additive"]
ColumnSourceKind = Literal["metric", "column", "derived"]
ColumnValueType = Literal["temporal", "numeric", "categorical", "boolean"]
ColumnSemanticRole = Literal["temporal", "dimension", "measure", "id"]
DataObjectSourceKind = Literal["warehouse", "duckdb"]
ExecutionMode = Literal["fast", "deep"]
GuardrailLane = Literal["green", "yellow"]
ChatRole = Literal["system", "user", "assistant", "tool"]
AgentEventKind = Literal[
    "thinking",
    "tool_start",
    "tool_result",
    "report_block",
    "waiting_user",
    "judge_start",
    "judge_result",
    "final",
    "error",
]
SessionStatus = Literal["active", "waiting_user", "completed", "failed"]
JudgeIssueSeverity = Literal["high", "medium"]
JudgeVerdictStatus = Literal["pass", "revise", "caveat_only", "degraded"]

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
EMBEDDING_DIMENSIONS = 1024
SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)
DUCKDB_MEMORY_LIMIT_RE = re.compile(r"^[1-9][0-9]*(?:B|KB|MB|GB|KiB|MiB|GiB)$")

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
    "DUCKDB_MEMORY_LIMIT_RE",
    "DataObjectMeta",
    "DataObjectSourceKind",
    "EMBEDDING_DIMENSIONS",
    "ExecutionMode",
    "GuardrailLane",
    "JudgeIssue",
    "JudgeIssueSeverity",
    "JudgeReview",
    "JudgeVerdictStatus",
    "PendingAsk",
    "SESSION_ID_PATTERN",
    "SESSION_ID_RE",
    "SHANGHAI_TZ",
    "SessionDetail",
    "SessionState",
    "SessionStatus",
    "SessionStore",
    "SessionTurnRecord",
    "check_object_invalidation_reason",
    "deserialize_column_display_meta",
    "deserialize_judge_review",
    "deserialize_pending_ask",
    "extract_frozen_at",
    "run_async",
    "serialize_column_display_meta",
    "serialize_judge_review",
    "serialize_pending_ask",
    "truncate_session_title",
]


def run_async(coro: Any) -> Any:
    """Run an async coroutine safely on Windows (psycopg3 requires SelectorEventLoop)."""
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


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
    value_type: ColumnValueType = "categorical"
    semantic_role: ColumnSemanticRole = "dimension"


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
class PendingAsk:
    """Persisted human-in-the-loop pause descriptor for waiting_user sessions."""

    tool_call_id: str
    turn_question: str
    question: str
    mode: ExecutionMode = "deep"
    enable_visualization: bool = True
    outline: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JudgeIssue:
    """One structured semantic or logical finding emitted by Self-Judge."""

    category: str
    severity: JudgeIssueSeverity
    finding: str
    suggestion: str = ""


@dataclass(frozen=True, slots=True)
class JudgeReview:
    """Persisted summary of a fresh-context Self-Judge review for one deep turn."""

    status: JudgeVerdictStatus
    model: str | None = None
    issues: tuple[JudgeIssue, ...] = ()
    revised: bool = False
    revision_steps: int = 0
    summary: str = ""
    error_message: str | None = None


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
    judge_review: JudgeReview | None = None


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
    pending_ask: PendingAsk | None = None


@dataclass(slots=True)
class SessionState:
    """Persisted or in-memory state for a multi-turn or pausable Agent session."""

    session_id: str
    messages: list[ChatMessage] = field(default_factory=list)
    data_objects: list[DataObjectMeta] = field(default_factory=list)
    status: SessionStatus = "active"
    pending_ask: PendingAsk | None = None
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
    """Complete async session persistence protocol shared by InMemory and PostgreSQL stores."""

    async def load(self, session_id: str) -> SessionState | None:
        """Load an existing session state by ID, or None if absent."""

    async def save(self, state: SessionState) -> None:
        """Persist or update a session state with optimistic locking."""

    async def get_session_detail(self, session_id: str, *, actor: str) -> SessionDetail:
        """Load read-only session detail enforcing actor ownership."""

    async def list_sessions(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List actor-owned sessions ordered by updated_at DESC."""

    async def delete_session(self, session_id: str, *, actor: str) -> None:
        """Delete one actor-owned session and its child turns/objects."""

    async def list_reports(
        self,
        *,
        actor: str,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """List actor-owned turns that generated visual report blocks."""

    async def load_frozen_object(
        self,
        session_id: str,
        obj_id: str,
        *,
        actor: str,
    ) -> dict[str, Any] | None:
        """Load the latest frozen snapshot of obj_id within an actor-owned session."""


def serialize_column_display_meta(col: ColumnDisplayMeta) -> dict[str, Any]:
    """Serialize ColumnDisplayMeta into a JSON-compatible dict."""
    return {
        "key": col.key,
        "display_name": col.display_name,
        "source_kind": col.source_kind,
        "lane": col.lane,
        "unit": col.unit,
        "metric_code": col.metric_code,
        "table_ref": col.table_ref,
        "column_name": col.column_name,
        "is_masked": col.is_masked,
        "has_value_anchors": col.has_value_anchors,
        "additivity": col.additivity,
        "value_type": col.value_type,
        "semantic_role": col.semantic_role,
    }


_VALID_COLUMN_VALUE_TYPES: frozenset[str] = frozenset(
    {"temporal", "numeric", "categorical", "boolean"}
)
_VALID_COLUMN_SEMANTIC_ROLES: frozenset[str] = frozenset({"temporal", "dimension", "measure", "id"})


def deserialize_column_display_meta(raw: Mapping[str, Any]) -> ColumnDisplayMeta:
    """Deserialize a stored ColumnDisplayMeta dict into a typed dataclass."""
    raw_value_type = raw.get("value_type")
    if raw_value_type is None:
        value_type: ColumnValueType = "categorical"
    elif isinstance(raw_value_type, str) and raw_value_type in _VALID_COLUMN_VALUE_TYPES:
        value_type = cast(ColumnValueType, raw_value_type)
    else:
        raise ValueError(f"Unsupported column value_type: {raw_value_type!r}")

    raw_semantic_role = raw.get("semantic_role")
    if raw_semantic_role is None:
        semantic_role: ColumnSemanticRole = "dimension"
    elif isinstance(raw_semantic_role, str) and raw_semantic_role in _VALID_COLUMN_SEMANTIC_ROLES:
        semantic_role = cast(ColumnSemanticRole, raw_semantic_role)
    else:
        raise ValueError(f"Unsupported column semantic_role: {raw_semantic_role!r}")

    return ColumnDisplayMeta(
        key=str(raw["key"]),
        display_name=str(raw["display_name"]),
        source_kind=cast(ColumnSourceKind, str(raw.get("source_kind", "column"))),
        lane=cast(GuardrailLane, str(raw.get("lane", "green"))),
        unit=None if raw.get("unit") is None else str(raw["unit"]),
        metric_code=None if raw.get("metric_code") is None else str(raw["metric_code"]),
        table_ref=None if raw.get("table_ref") is None else str(raw["table_ref"]),
        column_name=None if raw.get("column_name") is None else str(raw["column_name"]),
        is_masked=bool(raw.get("is_masked", False)),
        has_value_anchors=bool(raw.get("has_value_anchors", False)),
        additivity=(
            None if raw.get("additivity") is None else cast(Additivity, str(raw["additivity"]))
        ),
        value_type=value_type,
        semantic_role=semantic_role,
    )


def serialize_pending_ask(pending_ask: PendingAsk | None) -> dict[str, Any] | None:
    """Serialize PendingAsk into a JSON-compatible dict, or None."""
    if pending_ask is None:
        return None
    return {
        "tool_call_id": pending_ask.tool_call_id,
        "turn_question": pending_ask.turn_question,
        "question": pending_ask.question,
        "mode": pending_ask.mode,
        "enable_visualization": pending_ask.enable_visualization,
        "outline": list(pending_ask.outline),
        "options": list(pending_ask.options),
        "created_at": pending_ask.created_at.isoformat() if pending_ask.created_at else None,
    }


def deserialize_pending_ask(raw: Any) -> PendingAsk | None:
    """Deserialize a persisted PendingAsk JSON payload into a typed PendingAsk, or None."""
    if not isinstance(raw, Mapping):
        return None
    tool_call_id = raw.get("tool_call_id")
    question = raw.get("question")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        return None
    if not isinstance(question, str) or not question.strip():
        return None
    raw_mode = str(raw.get("mode", "deep"))
    mode: ExecutionMode = "fast" if raw_mode == "fast" else "deep"
    created_raw = raw.get("created_at")
    created_dt: datetime | None = None
    if isinstance(created_raw, datetime):
        created_dt = created_raw
    elif isinstance(created_raw, str) and created_raw.strip():
        try:
            created_dt = datetime.fromisoformat(created_raw)
        except ValueError:
            created_dt = None
    outline_raw = raw.get("outline") or ()
    options_raw = raw.get("options") or ()
    return PendingAsk(
        tool_call_id=tool_call_id.strip(),
        turn_question=str(raw.get("turn_question") or question),
        question=question.strip(),
        mode=mode,
        enable_visualization=bool(raw.get("enable_visualization", True)),
        outline=tuple(str(x) for x in outline_raw if str(x).strip()),
        options=tuple(str(x) for x in options_raw if str(x).strip()),
        created_at=created_dt,
    )


def serialize_judge_review(review: JudgeReview | None) -> dict[str, Any] | None:
    """Serialize JudgeReview into a JSON-compatible dict, or None."""
    if review is None:
        return None
    return {
        "status": review.status,
        "model": review.model,
        "revised": review.revised,
        "revision_steps": review.revision_steps,
        "summary": review.summary,
        "error_message": review.error_message,
        "issues": [
            {
                "category": issue.category,
                "severity": issue.severity,
                "finding": issue.finding,
                "suggestion": issue.suggestion,
            }
            for issue in review.issues
        ],
    }


def deserialize_judge_review(raw: Any) -> JudgeReview | None:
    """Deserialize a persisted JudgeReview JSON payload into a typed JudgeReview, or None."""
    if not isinstance(raw, Mapping):
        return None
    raw_status = str(raw.get("status") or "").strip()
    if raw_status not in ("pass", "revise", "caveat_only", "degraded"):
        return None
    raw_issues = raw.get("issues") or ()
    issues: list[JudgeIssue] = []
    for item in raw_issues:
        if not isinstance(item, Mapping):
            continue
        sev = str(item.get("severity") or "medium")
        severity: JudgeIssueSeverity = "high" if sev == "high" else "medium"
        issues.append(
            JudgeIssue(
                category=str(item.get("category") or "other"),
                severity=severity,
                finding=str(item.get("finding") or ""),
                suggestion=str(item.get("suggestion") or ""),
            )
        )
    return JudgeReview(
        status=cast(JudgeVerdictStatus, raw_status),
        model=None if raw.get("model") is None else str(raw["model"]),
        issues=tuple(issues),
        revised=bool(raw.get("revised", False)),
        revision_steps=int(raw.get("revision_steps", 0)),
        summary=str(raw.get("summary") or ""),
        error_message=None if raw.get("error_message") is None else str(raw["error_message"]),
    )


def truncate_session_title(text: str, max_len: int = 60) -> str:
    """Normalize whitespace and clamp a session/report title to max_len characters."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return "新对话"
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 3].rstrip() + "..."


def extract_frozen_at(
    frozen_objects: Mapping[str, Any] | None,
    fallback_dt: datetime | None,
) -> str | None:
    """Extract the first non-empty frozen_at ISO timestamp from frozen_objects, or fallback_dt."""
    if isinstance(frozen_objects, Mapping):
        for snap in frozen_objects.values():
            if isinstance(snap, Mapping):
                val = snap.get("frozen_at")
                if isinstance(val, str) and val.strip():
                    return val
    return fallback_dt.isoformat() if fallback_dt is not None else None
