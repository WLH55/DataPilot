"""Strict Agent state contracts, streaming events, and dependency-injection protocols.

This module stays strictly decoupled from database drivers, ORM layers, and web frameworks
so LangGraph orchestration can run identically against InMemorySaver or AsyncPostgresSaver.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal, Protocol, TypedDict, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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
from datapilot.data.guardrails.models import GuardrailContext, SqlCacheEntry, TableGuardrailSpec
from datapilot.data.post_gates import NumberGroundingReport
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage
from datapilot.llm.tokens import TokenCounter
from datapilot.memory.models import (
    InvalidationPlan,
    LineageRecord,
    LineageStatus,
    PreferenceScope,
    ResolvedPreference,
    UserPreference,
    ensure_aware_datetime,
)
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord
from datapilot.semantic.models import (
    AnswerabilityResult,
    BusinessEvent,
    BusinessRule,
    CertifiedFewShot,
    RetrievedContext,
    SemanticBundle,
    SemanticMetric,
    SemanticTerm,
    TableCatalogEntry,
    ValueAnchor,
)
from datapilot.semantic.skills import SkillDefinition, SkillKind

type RequestedMode = Literal["fast", "deep", "auto"]
type ResolvedMode = Literal["fast", "deep"]
type TurnStatus = Literal["ok", "refused", "interrupted", "cancelled", "error"]
type JudgeStatus = Literal["skipped", "passed", "revised_passed", "residual_warning", "unavailable"]
type OutlineAction = Literal["approve", "revise", "cancel"]
type SqlEventDecision = Literal[
    "allowed", "blocked", "blocked_fail_closed", "blocked_recoverable", "error"
]
type EntityExtractor = Callable[[str], Awaitable[Sequence[str]]]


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

    MODE_SELECTED = "mode_selected"
    ANSWERABLE_CHECKED = "answerable_checked"
    STEP_STARTED = "step_started"
    TOOL_CALLED = "tool_called"
    SQL_EXECUTED = "sql_executed"
    CHART_BLOCK = "chart_block"
    COMPACTION_APPLIED = "compaction_applied"
    OUTLINE_INTERRUPT = "outline_interrupt"
    ASK_USER_INTERRUPT = "ask_user_interrupt"
    VERIFICATION_STATUS = "verification_status"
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
    template_config: dict[str, Any] | None = None
    caption: SafeNote = ""


class AnalysisOutline(BaseModel):
    """Grounded Deep-mode analysis plan presented to the user before multi-step execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    objective: NonEmptyId
    planned_steps: tuple[str, ...] = ()
    target_tables: tuple[str, ...] = ()
    target_metrics: tuple[str, ...] = ()
    planned_charts: tuple[str, ...] = ()
    caveats: tuple[str, ...] = ()

    @field_validator(
        "planned_steps", "target_tables", "target_metrics", "planned_charts", "caveats"
    )
    @classmethod
    def _clean_outline_tuples(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_str_tuple(value)


class OutlineDecision(BaseModel):
    """Human-in-the-loop resume payload for Deep-mode outline confirmation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    action: OutlineAction
    feedback: str = ""

    @field_validator("feedback")
    @classmethod
    def _strip_feedback(cls, value: str) -> str:
        return value.strip()


class AskUserPayload(BaseModel):
    """Structured clarification request emitted when the agent invokes ask_user."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    question: NonEmptyId
    options: tuple[str, ...] = ()
    reason: str = ""

    @field_validator("options")
    @classmethod
    def _clean_options(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_str_tuple(value)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, value: str) -> str:
        return value.strip()


class AskUserDecision(BaseModel):
    """Human-in-the-loop resume payload answering or cancelling an ask_user interrupt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    answer: str = ""
    cancelled: bool = False

    @field_validator("answer")
    @classmethod
    def _strip_answer(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _require_answer_when_not_cancelled(self) -> AskUserDecision:
        if not self.cancelled and not self.answer:
            raise ValueError("answer must be non-empty when cancelled is False.")
        return self


class ProtectedWorkingMemory(BaseModel):
    """Segment 2 protected working board preserved verbatim across context compactions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tables: tuple[TableCatalogEntry, ...] = ()
    visible_tables: tuple[str, ...] = ()
    table_specs: dict[str, TableGuardrailSpec] = Field(default_factory=dict)
    terms: tuple[SemanticTerm, ...] = ()
    metrics: tuple[SemanticMetric, ...] = ()
    rules: tuple[BusinessRule, ...] = ()
    events: tuple[BusinessEvent, ...] = ()
    value_anchors: tuple[ValueAnchor, ...] = ()
    fewshots: tuple[CertifiedFewShot, ...] = ()
    catalog_directory: tuple[str, ...] = ()
    active_preferences: tuple[ResolvedPreference, ...] = ()
    data_objects: tuple[DataObjectMeta, ...] = ()
    lineage_statuses: dict[str, LineageStatus] = Field(default_factory=dict)
    lineage_stale_reasons: dict[str, str] = Field(default_factory=dict)
    missing_entities: tuple[str, ...] = ()
    semantic_version: NonEmptyId = "v1"

    @field_validator("visible_tables", "catalog_directory", "missing_entities")
    @classmethod
    def _clean_string_lists(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_str_tuple(value)

    def to_state_dict(self) -> dict[str, Any]:
        """Serialize into a 100% JSON/msgpack-safe dict for LangGraph checkpoint state."""
        return self.model_dump(mode="json")

    @classmethod
    def from_state_dict(cls, data: Mapping[str, Any] | None) -> ProtectedWorkingMemory:
        """Reconstruct a validated ProtectedWorkingMemory from checkpoint state."""
        if not data:
            return cls()
        return cls.model_validate(dict(data))

    def active_data_objects(self) -> tuple[DataObjectMeta, ...]:
        """Return DataObjectMeta entries whose lineage status is currently active."""
        return tuple(
            obj
            for obj in self.data_objects
            if self.lineage_statuses.get(obj.obj_id, LineageStatus.ACTIVE) is LineageStatus.ACTIVE
        )

    def with_lineage_records(self, records: Sequence[LineageRecord]) -> ProtectedWorkingMemory:
        """Return an updated copy synced with authoritative session LineageRecords."""
        objects = tuple(rec.meta for rec in records)
        statuses = {rec.meta.obj_id: rec.status for rec in records}
        reasons = {
            rec.meta.obj_id: rec.stale_reason
            for rec in records
            if rec.stale_reason is not None and rec.status is not LineageStatus.ACTIVE
        }
        return self.model_copy(
            update={
                "data_objects": objects,
                "lineage_statuses": statuses,
                "lineage_stale_reasons": reasons,
            }
        )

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

        events_by_key = {event.event_key: event for event in self.events}
        for event in ctx.events:
            events_by_key[event.event_key] = event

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
                "events": tuple(events_by_key.values()),
                "value_anchors": tuple(anchors_by_key.values()),
                "fewshots": tuple(shots_by_key.values()),
                "catalog_directory": merged_directory,
            }
        )


class AgentEvent(BaseModel):
    """Single real-time event emitted during an orchestrator turn."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    event_type: AgentEventType
    trace_id: NonEmptyId
    session_id: NonEmptyId
    step: int = Field(default=0, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("timestamp")
    @classmethod
    def _normalize_timestamp(cls, value: datetime) -> datetime:
        return ensure_aware_datetime(value)


class AgentTurnRequest(BaseModel):
    """External turn request entering AgentOrchestrator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: NonEmptyId
    question: NonEmptyId
    user_context: UserContext
    mode: RequestedMode = "auto"
    current_instructions: dict[str, Any] = Field(default_factory=dict)
    auto_approve_outline: bool = False
    max_context_tokens: int = Field(default=128_000, gt=0)
    reference_time: datetime | None = None

    @field_validator("reference_time")
    @classmethod
    def _normalize_reference_time(cls, value: datetime | None) -> datetime | None:
        return ensure_aware_datetime(value) if value is not None else None


class AgentTurnResult(BaseModel):
    """Final or interrupted outcome returned by AgentOrchestrator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_id: NonEmptyId
    session_id: NonEmptyId
    status: TurnStatus
    mode: ResolvedMode
    answer_text: str = ""
    charts: tuple[ChartBlockPayload, ...] = ()
    sql_logs: tuple[SqlExecutionEventPayload, ...] = ()
    outline: AnalysisOutline | None = None
    interrupt_payload: dict[str, Any] | None = None
    risk_banner: str | None = None
    grounding_passed: bool = False
    judge_status: JudgeStatus = "skipped"
    active_obj_ids: tuple[str, ...] = ()
    proposed_preferences: tuple[str, ...] = ()
    error_code: str | None = None
    brake_reason: str | None = None


class AgentGraphState(TypedDict, total=False):
    """100% JSON/msgpack-serializable LangGraph state (no runtime handles or DB pools)."""

    trace_id: str
    session_id: str
    question: str
    requested_mode: RequestedMode
    resolved_mode: ResolvedMode
    user_context: dict[str, Any]
    current_instructions: dict[str, Any]
    auto_approve_outline: bool
    max_context_tokens: int
    reference_time: str | None

    messages: list[dict[str, Any]]
    rolling_summary: str
    compaction_count: int
    last_compaction_tier: str | None

    working_memory: dict[str, Any]
    loaded_skills: dict[str, dict[str, Any]]

    answerable: bool
    answerable_coverage: float
    answerable_reason: str
    outline: dict[str, Any] | None
    outline_approved: bool
    outline_revision_count: int
    outline_feedback: str
    pending_interrupt: dict[str, Any] | None

    step_count: int
    sql_retry_count: int
    consecutive_invalid_args: int
    tool_error_count: int
    call_signature_counts: dict[str, int]
    last_call_signature: str | None
    consecutive_repeat_count: int
    brake_reason: str | None

    charts: list[dict[str, Any]]
    sql_logs: list[dict[str, Any]]
    proposed_preferences: list[str]
    events: list[dict[str, Any]]
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    draft_answer: str
    answer_text: str
    grounding_passed: bool
    grounding_rewrite_count: int
    judge_status: JudgeStatus
    judge_findings: list[str]
    judge_revision_count: int
    risk_banner: str | None
    status: TurnStatus
    error_code: str | None
    error_message: str | None


@runtime_checkable
class LlmRouterProtocol(Protocol):
    """Structural contract for four-role async LLM chat routing."""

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
    """Structural contract for hybrid semantic retrieval and answerability pre-check."""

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

    async def check_answerable(
        self,
        question: str,
        *,
        entity_extractor: EntityExtractor | None = None,
        min_coverage: float = 1.0,
    ) -> AnswerabilityResult: ...


@runtime_checkable
class SemanticStoreProtocol(Protocol):
    """Structural contract for semantic catalog bundle lookups."""

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle: ...


@runtime_checkable
class SkillRegistryProtocol(Protocol):
    """Structural contract for pure-data chart template and analysis SOP lookup."""

    async def list_skills(
        self,
        *,
        user_id: str | None = None,
        department_id: str | None = None,
        kind: SkillKind | None = None,
    ) -> list[SkillDefinition]: ...

    async def get_skill(
        self,
        skill_key: str,
        *,
        user_id: str | None = None,
        department_id: str | None = None,
    ) -> SkillDefinition | None: ...


@runtime_checkable
class DataExecutorProtocol(Protocol):
    """Structural contract for Layer 2 guarded warehouse/DuckDB execution and number grounding."""

    @property
    def store(self) -> ParquetStore: ...

    async def run_warehouse_sql(
        self,
        sql: str,
        adapter: WarehouseAdapter,
        ctx: GuardrailContext,
        *,
        obj_id: str | None = None,
        cached_entry: SqlCacheEntry | None = None,
        filter_signature: str | None = None,
        max_rows: int = 10_000,
        preview_max_rows: int = 40,
        preview_max_cell_chars: int = 200,
        preview_max_total_chars: int = 8000,
        column_additivity: Mapping[str, Additivity] | None = None,
        enable_zero_row_probes: bool = True,
        max_zero_row_probes: int = 3,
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
    """Structural contract for DataObject DAG lineage and partial invalidation."""

    async def record_object(
        self,
        meta: DataObjectMeta,
        *,
        session_id: str,
        user_id: str = "",
        ttl_hours: int | None = None,
    ) -> LineageRecord: ...

    async def list_session_objects(self, session_id: str) -> list[LineageRecord]: ...

    async def apply_invalidation(
        self,
        session_id: str,
        changed_obj_ids: Collection[str] = (),
        *,
        now: datetime | None = None,
        mark_cross_day_stale: bool = True,
    ) -> InvalidationPlan: ...


@runtime_checkable
class PreferenceManagerProtocol(Protocol):
    """Structural contract for explicit-confirmation user/department preference memory."""

    async def propose(
        self,
        scope: PreferenceScope,
        owner_id: str,
        preference_key: str,
        preference_value: Any,
        *,
        description: str = "",
        now: datetime | None = None,
    ) -> UserPreference: ...

    async def load_active_preferences(
        self,
        user_id: str,
        department_id: str | None = None,
        *,
        current_instructions: Mapping[str, Any] | None = None,
        max_items: int = 20,
        now: datetime | None = None,
    ) -> list[ResolvedPreference]: ...


@runtime_checkable
class AuditStoreProtocol(Protocol):
    """Structural contract for request trace and SQL compliance ledger persistence."""

    async def save_trace(self, record: AuditTraceRecord) -> AuditTraceRecord: ...

    async def save_sql_log(self, record: SqlAuditRecord) -> SqlAuditRecord: ...

    async def get_trace(self, trace_id: str) -> AuditTraceRecord | None: ...

    async def list_sql_logs(self, trace_id: str) -> list[SqlAuditRecord]: ...


@dataclass(slots=True)
class ToolRuntimeDeps:
    """Injected runtime services passed via closure/context (never persisted in graph state)."""

    llm_router: LlmRouterProtocol
    retriever: SemanticRetrieverProtocol
    data_executor: DataExecutorProtocol
    adapters: Mapping[str, WarehouseAdapter] = field(default_factory=dict)
    semantic_store: SemanticStoreProtocol | None = None
    skill_registry: SkillRegistryProtocol | None = None
    lineage_manager: LineageManagerProtocol | None = None
    preference_manager: PreferenceManagerProtocol | None = None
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
    "AnalysisOutline",
    "AskUserDecision",
    "AskUserPayload",
    "AuditStoreProtocol",
    "ChartBlockPayload",
    "DataExecutorProtocol",
    "EntityExtractor",
    "JudgeStatus",
    "LineageManagerProtocol",
    "LlmRouterProtocol",
    "OutlineAction",
    "OutlineDecision",
    "PreferenceManagerProtocol",
    "ProtectedWorkingMemory",
    "RequestedMode",
    "ResolvedMode",
    "SemanticRetrieverProtocol",
    "SemanticStoreProtocol",
    "SkillRegistryProtocol",
    "SqlEventDecision",
    "SqlExecutionEventPayload",
    "ToolRuntimeDeps",
    "TurnStatus",
]
