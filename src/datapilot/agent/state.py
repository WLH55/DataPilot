"""Minimal Agent state contracts, streaming events, and dependency-injection protocols.

This module stays strictly decoupled from database drivers, ORM layers, and web frameworks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from datapilot.core.contracts import (
    Additivity,
    ChartSpec,
    ChartType,
    DataObjectMeta,
    SafeNote,
)
from datapilot.core.security import NonEmptyId, UserContext
from datapilot.data.adapters.base import WarehouseAdapter
from datapilot.data.executor import DuckDBExecutionResult, WarehouseExecutionResult
from datapilot.data.guardrails.models import GuardrailContext, TableGuardrailSpec
from datapilot.data.post_gates import NumberGroundingReport
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage
from datapilot.llm.tokens import TokenCounter
from datapilot.memory.models import LineageRecord, ensure_aware_datetime
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord
from datapilot.semantic.models import (
    BusinessRule,
    CertifiedFewShot,
    RetrievedContext,
    SemanticBundle,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)

type TurnStatus = Literal["ok", "refused", "error"]
type SqlEventDecision = Literal[
    "allowed", "blocked", "blocked_fail_closed", "blocked_recoverable", "error"
]


def _clean_str_tuple(values: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return tuple(cleaned)


class AgentEventType(StrEnum):
    """Structured lifecycle and transparency event types yielded by AgentOrchestrator."""

    STEP_STARTED = "step_started"
    TOOL_CALLED = "tool_called"
    SQL_EXECUTED = "sql_executed"
    CHART_BLOCK = "chart_block"
    FINAL_REPORT = "final_report"
    ERROR = "error"


class SqlExecutionEventPayload(BaseModel):
    """Transparent SQL execution and guardrail audit payload for real-time streaming."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: Literal["run_warehouse_sql", "run_duckdb_sql"]
    datasource_id: str | None = None
    engine: NonEmptyId
    raw_sql: NonEmptyId
    executed_sql: str | None = None
    rls_applied: bool = False
    obj_id: str | None = None
    row_count: int | None = Field(default=None, ge=0)
    elapsed_ms: float | None = Field(default=None, ge=0.0)
    upstream_ids: tuple[str, ...] = ()
    decision: SqlEventDecision = "allowed"
    error_code: str | None = None

    @field_validator("upstream_ids")
    @classmethod
    def _clean_upstreams(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_str_tuple(value)


class ChartBlockPayload(BaseModel):
    """Validated pure-data ChartSpec bundle with eligible switch targets for UI rendering."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    spec: ChartSpec
    eligible_chart_types: tuple[ChartType, ...] = Field(min_length=1)
    caption: SafeNote = ""


class ProtectedWorkingMemory(BaseModel):
    """Grounded semantic assets and active DataObjects carried across a single turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tables: tuple[TableCatalogEntry, ...] = ()
    visible_tables: tuple[str, ...] = ()
    table_specs: dict[str, TableGuardrailSpec] = Field(default_factory=dict)
    terms: tuple[SemanticTerm, ...] = ()
    metrics: tuple[SemanticMetric, ...] = ()
    rules: tuple[BusinessRule, ...] = ()
    value_anchors: tuple[ValueAnchor, ...] = ()
    fewshots: tuple[CertifiedFewShot, ...] = ()
    catalog_directory: tuple[str, ...] = ()
    data_objects: tuple[DataObjectMeta, ...] = ()
    semantic_version: NonEmptyId = "v1"

    @field_validator("visible_tables", "catalog_directory")
    @classmethod
    def _clean_string_lists(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_str_tuple(value)

    def to_state_dict(self) -> dict[str, Any]:
        """Serialize into a JSON/msgpack-safe dict for LangGraph state."""
        return self.model_dump(mode="json")

    @classmethod
    def from_state_dict(cls, data: Mapping[str, Any] | None) -> ProtectedWorkingMemory:
        """Reconstruct a validated ProtectedWorkingMemory from graph state."""
        if not data:
            return cls()
        return cls.model_validate(dict(data))

    def active_data_objects(self) -> tuple[DataObjectMeta, ...]:
        """Return all registered DataObjectMeta entries in this turn."""
        return self.data_objects

    def merge_retrieved_context(self, ctx: RetrievedContext) -> ProtectedWorkingMemory:
        """Merge a RetrievedContext packet into working memory without duplicating assets."""
        tables_by_fqn = {tbl.table_fqn: tbl for tbl in self.tables}
        for tbl in ctx.tables:
            tables_by_fqn[tbl.table_fqn] = tbl

        terms_by_name = {term.name: term for term in self.terms}
        for term in ctx.terms:
            terms_by_name[term.name] = term

        metrics_by_name = {metric.name: metric for metric in self.metrics}
        for metric in ctx.metrics:
            metrics_by_name[metric.name] = metric

        rules_by_key = {rule.rule_key: rule for rule in self.rules}
        for rule in ctx.rules:
            rules_by_key[rule.rule_key] = rule

        anchors_by_key = {(a.table_fqn, a.column_name, a.raw_value): a for a in self.value_anchors}
        for anchor in ctx.value_anchors:
            anchors_by_key[(anchor.table_fqn, anchor.column_name, anchor.raw_value)] = anchor

        shots_by_key = {(s.question, s.dialect): s for s in self.fewshots}
        for shot in ctx.fewshots:
            shots_by_key[(shot.question, shot.dialect)] = shot

        merged_specs = {**self.table_specs, **ctx.table_specs}
        merged_directory = _clean_str_tuple((*self.catalog_directory, *ctx.catalog_directory))
        return self.model_copy(
            update={
                "tables": tuple(tables_by_fqn.values()),
                "table_specs": merged_specs,
                "terms": tuple(terms_by_name.values()),
                "metrics": tuple(metrics_by_name.values()),
                "rules": tuple(rules_by_key.values()),
                "value_anchors": tuple(anchors_by_key.values()),
                "fewshots": tuple(shots_by_key.values()),
                "catalog_directory": merged_directory,
            }
        )


class AgentTurnRequest(BaseModel):
    """External turn request entering AgentOrchestrator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: NonEmptyId
    question: NonEmptyId
    user_context: UserContext
    history: tuple[dict[str, Any], ...] = ()
    max_context_tokens: int = Field(default=128_000, gt=0)


class AgentTurnResult(BaseModel):
    """Final outcome returned by AgentOrchestrator and attached to the terminal SSE event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: NonEmptyId
    session_id: NonEmptyId
    status: TurnStatus
    answer_text: str = ""
    charts: tuple[ChartBlockPayload, ...] = ()
    sql_logs: tuple[SqlExecutionEventPayload, ...] = ()
    grounding_passed: bool = False
    active_obj_ids: tuple[str, ...] = ()
    data_objects: tuple[DataObjectMeta, ...] = ()
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    error_code: str | None = None
    brake_reason: str | None = None


class AgentEvent(BaseModel):
    """Single real-time event emitted during an orchestrator turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_type: AgentEventType
    trace_id: NonEmptyId
    session_id: NonEmptyId
    step: int = Field(default=0, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    result: AgentTurnResult | None = Field(default=None, exclude=True)

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class AgentGraphState(TypedDict, total=False):
    """JSON/msgpack-serializable LangGraph state for the 2-node ReAct loop."""

    trace_id: str
    session_id: str
    question: str
    user_context: dict[str, Any]
    max_context_tokens: int

    messages: list[dict[str, Any]]
    working_memory: dict[str, Any]

    step_count: int
    sql_retry_count: int
    last_call_signature: str | None
    consecutive_repeat_count: int
    brake_reason: str | None

    charts: list[dict[str, Any]]
    sql_logs: list[dict[str, Any]]
    events: list[dict[str, Any]]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    answer_text: str
    grounding_passed: bool
    grounding_rewrite_count: int
    status: TurnStatus
    error_code: str | None
    error_message: str | None


@runtime_checkable
class LlmRouterProtocol(Protocol):
    """Structural contract for async LLM chat routing."""

    async def chat(
        self,
        role: ModelRole,
        messages: Sequence[LlmMessage | Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ChatCompletionResult: ...


@runtime_checkable
class SemanticRetrieverProtocol(Protocol):
    """Structural contract for hybrid semantic retrieval."""

    async def retrieve_context(
        self,
        question: str,
        *,
        datasource_id: str | None = None,
        date_range: tuple[datetime, datetime] | None = None,
        table_limit: int = 6,
        metric_limit: int = 5,
        term_limit: int = 5,
        fewshot_limit: int = 3,
        catalog_fallback_max_tables: int = 50,
    ) -> RetrievedContext: ...


@runtime_checkable
class SemanticStoreProtocol(Protocol):
    """Structural contract for semantic catalog bundle lookups."""

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle: ...


@runtime_checkable
class DataExecutorProtocol(Protocol):
    """Structural contract for guarded warehouse/DuckDB execution and number grounding."""

    @property
    def store(self) -> ParquetStore: ...

    async def run_warehouse_sql(
        self,
        sql: str,
        adapter: WarehouseAdapter,
        ctx: GuardrailContext,
        *,
        obj_id: str | None = None,
        max_rows: int = 10_000,
        preview_max_rows: int = 40,
        preview_max_cell_chars: int = 200,
        preview_max_total_chars: int = 8000,
        column_additivity: Mapping[str, Additivity] | None = None,
    ) -> WarehouseExecutionResult: ...

    def run_duckdb_sql(
        self,
        sql: str,
        objects: Sequence[DataObjectMeta],
        *,
        output_obj_id: str | None = None,
        filter_signature: str = "",
        column_additivity: Mapping[str, Additivity] | None = None,
        preview_max_rows: int = 40,
        preview_max_cell_chars: int = 200,
        preview_max_total_chars: int = 8000,
        pii_columns: frozenset[str] = frozenset(),
    ) -> DuckDBExecutionResult: ...

    def verify_answer_numbers(
        self,
        answer_text: str,
        objects: Sequence[DataObjectMeta],
        *,
        abs_tol: float = 0.02,
        rel_tol: float = 0.005,
    ) -> NumberGroundingReport: ...

    def format_grounded_fallback_summary(
        self,
        objects: Sequence[DataObjectMeta],
        *,
        max_rows: int = 10,
    ) -> str: ...


@runtime_checkable
class LineageManagerProtocol(Protocol):
    """Structural contract for registering immutable DataObject metadata."""

    async def record_object(
        self,
        meta: DataObjectMeta,
        *,
        session_id: str,
        user_id: str = "",
        ttl_hours: int | None = None,
    ) -> LineageRecord: ...


@runtime_checkable
class AuditStoreProtocol(Protocol):
    """Structural contract for request trace and SQL compliance ledger persistence."""

    async def save_trace(self, record: AuditTraceRecord) -> AuditTraceRecord: ...

    async def save_sql_log(self, record: SqlAuditRecord) -> SqlAuditRecord: ...

    async def get_trace(self, trace_id: str) -> AuditTraceRecord | None: ...

    async def list_sql_logs(self, trace_id: str) -> list[SqlAuditRecord]: ...


@dataclass(slots=True)
class ToolRuntimeDeps:
    """Injected runtime services passed via closure (never persisted in graph state)."""

    llm_router: LlmRouterProtocol
    retriever: SemanticRetrieverProtocol
    data_executor: DataExecutorProtocol
    adapters: Mapping[str, WarehouseAdapter] = field(default_factory=dict)
    semantic_store: SemanticStoreProtocol | None = None
    lineage_manager: LineageManagerProtocol | None = None
    audit_store: AuditStoreProtocol | None = None
    token_counter: TokenCounter = field(default_factory=TokenCounter)
    default_datasource_id: str = "default"
    max_context_tokens: int = 128_000

    def __post_init__(self) -> None:
        cleaned_ds = self.default_datasource_id.strip()
        if not cleaned_ds:
            raise ValueError("default_datasource_id must be non-empty.")
        self.default_datasource_id = cleaned_ds
        if self.max_context_tokens <= 0:
            raise ValueError("max_context_tokens must be positive.")


__all__ = [
    "AgentEvent",
    "AgentEventType",
    "AgentGraphState",
    "AgentTurnRequest",
    "AgentTurnResult",
    "AuditStoreProtocol",
    "ChartBlockPayload",
    "DataExecutorProtocol",
    "LineageManagerProtocol",
    "LlmRouterProtocol",
    "ProtectedWorkingMemory",
    "SemanticRetrieverProtocol",
    "SemanticStoreProtocol",
    "SqlEventDecision",
    "SqlExecutionEventPayload",
    "ToolRuntimeDeps",
    "TurnStatus",
]
