"""Zero-framework cross-phase shared contracts for DataPilot."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

Additivity = Literal["additive", "semi_additive", "non_additive"]
ColumnSourceKind = Literal["metric", "column", "derived"]
GuardrailLane = Literal["green", "yellow"]
ChatRole = Literal["system", "user", "assistant", "tool"]
AgentEventKind = Literal["thinking", "tool_start", "tool_result", "final"]
SessionStatus = Literal["active", "waiting_user", "completed", "failed"]

__all__ = [
    "Additivity",
    "AgentEvent",
    "AgentEventKind",
    "ChatMessage",
    "ChatRole",
    "ChatToolCall",
    "ColumnDisplayMeta",
    "ColumnSourceKind",
    "DataObjectMeta",
    "GuardrailLane",
    "SessionState",
    "SessionStatus",
    "SessionStore",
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


@dataclass(slots=True)
class SessionState:
    """Persisted or in-memory state for a multi-turn or pausable Agent session."""

    session_id: str
    messages: list[ChatMessage] = field(default_factory=list)
    data_objects: list[DataObjectMeta] = field(default_factory=list)
    status: SessionStatus = "active"
    pending_tool_call_id: str | None = None


@runtime_checkable
class SessionStore(Protocol):
    """Minimal async session persistence protocol (in-memory in Spec A, PG in Spec B/D)."""

    async def load(self, session_id: str) -> SessionState | None:
        """Load an existing session state by ID, or None if absent."""

    async def save(self, state: SessionState) -> None:
        """Persist or update a session state."""
