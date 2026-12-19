"""Frozen Pydantic v2 semantic layer contracts, schema fingerprints, and provider protocols."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.security import NonEmptyId, RowFilter, SqlIdent
from datapilot.data.guardrails.models import TableFqn, TableGuardrailSpec

type SemanticStatus = Literal["draft", "certified", "incompatible", "deprecated"]
type ActiveStatus = Literal["active", "inactive", "deprecated"]
type EmbeddingCollection = Literal["table", "column", "term", "metric", "fewshot"]


def compute_schema_fingerprint(columns: Sequence[tuple[str, str]]) -> str:
    """Compute a deterministic SHA-256 hash over sorted lowercased (column, type) pairs."""
    normalized = sorted(
        (col_name.strip().lower(), data_type.strip().lower()) for col_name, data_type in columns
    )
    payload = json.dumps(normalized, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _strip_tuple(values: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    return tuple(cleaned)


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Structural protocol decoupling semantic retrieval from the LLM gateway."""

    @property
    def is_embed_configured(self) -> bool: ...

    async def embed_if_configured(self, texts: Sequence[str]) -> list[list[float]] | None: ...


class ColumnCatalogEntry(BaseModel):
    """Catalog metadata for a single physical warehouse column."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    table_id: str = ""
    column_name: SqlIdent
    data_type: NonEmptyId
    logical_type: LogicalDataType = LogicalDataType.DIMENSION
    description: str = ""
    synonyms: tuple[str, ...] = ()
    additivity: Additivity = Additivity.NONE
    is_nullable: bool = True
    is_primary_key: bool = False
    is_partition_key: bool = False
    is_time_column: bool = False
    is_pii: bool = False
    is_forbidden: bool = False
    distinct_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    date_format: str | None = None
    sample_values: tuple[str, ...] = ()
    ordinal_position: int = Field(default=0, ge=0)
    status: SemanticStatus = "draft"

    @field_validator("synonyms", "sample_values")
    @classmethod
    def _clean_string_tuples(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)


class TableCatalogEntry(BaseModel):
    """Catalog metadata for a physical warehouse table and its columns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    datasource_id: NonEmptyId = "default"
    dialect: SqlIdent
    table_fqn: TableFqn
    display_name: str = ""
    description: str = ""
    synonyms: tuple[str, ...] = ()
    table_role: Literal["fact", "dimension"] = "fact"
    storage_model: str | None = None
    primary_key: tuple[SqlIdent, ...] = ()
    partition_column: SqlIdent | None = None
    partition_format: Literal["date", "int_yyyymmdd"] = "date"
    max_partition_span_days: int | None = Field(default=90, ge=1)
    required_filters: tuple[RowFilter, ...] = ()
    time_columns: tuple[SqlIdent, ...] = ()
    row_count_estimate: int | None = Field(default=None, ge=0)
    schema_fingerprint: str = ""
    status: SemanticStatus = "draft"
    semantic_version: NonEmptyId = "v1"
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    columns: tuple[ColumnCatalogEntry, ...] = ()

    @field_validator("synonyms")
    @classmethod
    def _clean_synonyms(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)

    @field_validator("primary_key")
    @classmethod
    def _dedup_primary_key(cls, value: tuple[SqlIdent, ...]) -> tuple[SqlIdent, ...]:
        return tuple(dict.fromkeys(value))

    def to_guardrail_spec(
        self, extra_required_filters: Sequence[RowFilter] = ()
    ) -> TableGuardrailSpec:
        """Translate semantic table metadata into a Layer 2 TableGuardrailSpec."""
        pk = self.primary_key or tuple(
            dict.fromkeys(col.column_name for col in self.columns if col.is_primary_key)
        )
        part_col = self.partition_column or next(
            (col.column_name for col in self.columns if col.is_partition_key), None
        )
        col_additivity: dict[str, Additivity] = {
            col.column_name: col.additivity
            for col in self.columns
            if col.additivity is not Additivity.NONE
        }
        time_cols = frozenset(self.time_columns) | frozenset(
            col.column_name for col in self.columns if col.is_time_column
        )
        merged_filters = tuple(dict.fromkeys((*self.required_filters, *extra_required_filters)))
        return TableGuardrailSpec(
            table_fqn=self.table_fqn,
            table_role=self.table_role,
            primary_key=pk,
            partition_column=part_col,
            partition_format=self.partition_format,
            max_partition_span_days=self.max_partition_span_days,
            column_additivity=col_additivity,
            time_columns=time_cols,
            required_filters=merged_filters,
        )


class SemanticTerm(BaseModel):
    """Business glossary term linking colloquial concepts to tables and columns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    name: NonEmptyId
    display_name: str = ""
    description: str = ""
    synonyms: tuple[str, ...] = ()
    related_tables: tuple[str, ...] = ()
    related_columns: tuple[str, ...] = ()
    domain: str | None = None
    status: SemanticStatus = "draft"
    semantic_version: NonEmptyId = "v1"

    @field_validator("synonyms", "related_tables", "related_columns")
    @classmethod
    def _clean_tuples(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)


class MetricRoute(BaseModel):
    """Single physical table route capable of computing a semantic metric."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    table_fqn: TableFqn
    priority: int = Field(default=1, ge=1)
    expression: str = ""
    grain: tuple[SqlIdent, ...] = ()
    filters: tuple[RowFilter, ...] = ()
    notes: str = ""


class SemanticMetric(BaseModel):
    """Governed business metric with multi-table routes and three-state additivity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    name: NonEmptyId
    display_name: str = ""
    description: str = ""
    synonyms: tuple[str, ...] = ()
    expression: str = ""
    additivity: Additivity = Additivity.ADDITIVE
    unit: str | None = None
    routes: tuple[MetricRoute, ...] = ()
    required_dimensions: tuple[str, ...] = ()
    default_filters: tuple[RowFilter, ...] = ()
    domain: str | None = None
    status: SemanticStatus = "draft"
    semantic_version: NonEmptyId = "v1"

    @field_validator("synonyms", "required_dimensions")
    @classmethod
    def _clean_tuples(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)


class BusinessRule(BaseModel):
    """Declarative domain caveat or calculation rule bound to tables or metrics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    rule_key: NonEmptyId
    name: NonEmptyId
    description: str = ""
    rule_type: NonEmptyId = "general"
    rule_body: NonEmptyId
    applies_to_tables: tuple[str, ...] = ()
    applies_to_metrics: tuple[str, ...] = ()
    severity: Literal["info", "warning", "error"] = "warning"
    status: ActiveStatus = "active"
    semantic_version: NonEmptyId = "v1"

    @field_validator("applies_to_tables", "applies_to_metrics")
    @classmethod
    def _clean_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)


class BusinessEvent(BaseModel):
    """Time-bounded operational or business annotation affecting tables or metrics."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    event_key: NonEmptyId
    title: NonEmptyId
    description: str = ""
    event_type: NonEmptyId = "business"
    start_time: datetime
    end_time: datetime | None = None
    affected_tables: tuple[str, ...] = ()
    affected_metrics: tuple[str, ...] = ()
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    status: ActiveStatus = "active"

    @field_validator("affected_tables", "affected_metrics")
    @classmethod
    def _clean_targets(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)

    @model_validator(mode="after")
    def _validate_window(self) -> BusinessEvent:
        if self.end_time is not None and self.end_time < self.start_time:
            raise ValueError("BusinessEvent end_time must not precede start_time.")
        return self


class ValueAnchor(BaseModel):
    """Concrete dimension literal linking a stored column value to its owning table."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    table_id: str = ""
    table_fqn: TableFqn
    column_name: SqlIdent
    raw_value: NonEmptyId
    normalized_value: str = ""
    display_label: str | None = None
    frequency: int = Field(default=1, ge=0)

    @model_validator(mode="after")
    def _fill_normalized_value(self) -> ValueAnchor:
        normalized = (self.normalized_value or self.raw_value).strip().lower()
        object.__setattr__(self, "normalized_value", normalized)
        return self


class CertifiedFewShot(BaseModel):
    """Verified question-to-SQL exemplar for retrieval grounding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = ""
    question: NonEmptyId
    sql: NonEmptyId
    dialect: SqlIdent = "mysql"
    referenced_tables: tuple[str, ...] = ()
    referenced_metrics: tuple[str, ...] = ()
    notes: str = ""
    status: SemanticStatus = "certified"
    semantic_version: NonEmptyId = "v1"

    @field_validator("referenced_tables", "referenced_metrics")
    @classmethod
    def _clean_refs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return _strip_tuple(value)


class SemanticEmbeddingRecord(BaseModel):
    """Vector embedding payload stored in semantic_embeddings (unfixed HALFVEC)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    collection: EmbeddingCollection
    asset_id: NonEmptyId
    parent_table_id: str | None = None
    model_name: NonEmptyId
    dimensions: int = Field(ge=1)
    source_text: str = ""
    embedding: tuple[float, ...]
    content_hash: str = ""

    @model_validator(mode="after")
    def _validate_dimensions_and_hash(self) -> SemanticEmbeddingRecord:
        if len(self.embedding) != self.dimensions:
            raise ValueError(
                f"Embedding length ({len(self.embedding)}) does not match dimensions "
                f"({self.dimensions})."
            )
        if not self.content_hash and self.source_text:
            digest = hashlib.sha256(self.source_text.encode("utf-8")).hexdigest()
            object.__setattr__(self, "content_hash", digest)
        return self


class SemanticBundle(BaseModel):
    """Portable domain-agnostic YAML/JSON bundle for semantic catalog import and export."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    semantic_version: NonEmptyId = "v1"
    tables: tuple[TableCatalogEntry, ...] = ()
    terms: tuple[SemanticTerm, ...] = ()
    metrics: tuple[SemanticMetric, ...] = ()
    rules: tuple[BusinessRule, ...] = ()
    events: tuple[BusinessEvent, ...] = ()
    value_anchors: tuple[ValueAnchor, ...] = ()
    fewshots: tuple[CertifiedFewShot, ...] = ()


class RetrievedContext(BaseModel):
    """Structured semantic grounding packet emitted by SemanticRetriever."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tables: tuple[TableCatalogEntry, ...] = ()
    table_specs: dict[str, TableGuardrailSpec] = Field(default_factory=dict)
    terms: tuple[SemanticTerm, ...] = ()
    metrics: tuple[SemanticMetric, ...] = ()
    rules: tuple[BusinessRule, ...] = ()
    events: tuple[BusinessEvent, ...] = ()
    value_anchors: tuple[ValueAnchor, ...] = ()
    fewshots: tuple[CertifiedFewShot, ...] = ()
    catalog_directory: tuple[str, ...] = ()


class AnswerabilityResult(BaseModel):
    """Fail-closed entity coverage verdict before issuing warehouse queries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    answerable: bool
    coverage: float = Field(ge=0.0, le=1.0)
    required_entities: tuple[str, ...] = ()
    covered_entities: tuple[str, ...] = ()
    missing_entities: tuple[str, ...] = ()
    reason: str = ""
