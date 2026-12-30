"""Pydantic v2 contracts and stable identities for semantic-layer assets."""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

AssetStatus = Literal["active", "disabled"]
TableCategory = Literal["business", "dictionary"]
Additivity = Literal["additive", "semi_additive", "non_additive"]
PrivacyLevel = Literal["normal", "masked", "pii", "confidential"]
JoinCardinality = Literal["one_to_one", "many_to_one", "one_to_many", "many_to_many"]


class AssetType(StrEnum):
    """Supported semantic asset types stored in semantic_assets."""

    DOMAIN = "domain"
    TABLE = "table"
    COLUMN = "column"
    VALUE_ANCHOR = "value_anchor"
    JOIN = "join"
    METRIC = "metric"
    RULE = "rule"
    VERIFIED_QUERY = "verified_query"


def _reject_whitespace(value: str, field_label: str) -> None:
    if any(ch.isspace() for ch in value):
        raise ValueError(f"{field_label} must not contain whitespace")


def _validate_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("must not be empty or whitespace")
    return stripped


def _validate_raw_value(value: str) -> str:
    if not value.strip():
        raise ValueError("raw_value must not be empty or whitespace-only")
    return value


def _validate_table_part(value: str) -> str:
    if not value:
        raise ValueError("must not be empty")
    _reject_whitespace(value, "identifier")
    if "|" in value or ":" in value:
        raise ValueError("must not contain '|' or ':'")
    return value


def _validate_column_name(value: str) -> str:
    if not value:
        raise ValueError("column_name must not be empty")
    _reject_whitespace(value, "column_name")
    if any(ch in value for ch in "|:,()"):
        raise ValueError("column_name must not contain '|', ':', ',', '(', or ')'")
    return value


def _validate_table_ref(value: str) -> str:
    if not value:
        raise ValueError("table_ref must not be empty")
    _reject_whitespace(value, "table_ref")
    if "|" in value:
        raise ValueError("table_ref must not contain '|'")
    parts = value.split(":")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("table_ref must use '{datasource}:{table_fqn}' format")
    return value


def _validate_timezone(value: str) -> str:
    if not value:
        raise ValueError("timezone must not be empty")
    _reject_whitespace(value, "timezone")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"invalid IANA timezone: {value!r}") from exc
    return value


CodeStr = Annotated[str, StringConstraints(pattern=CODE_RE)]
NonEmptyStr = Annotated[str, AfterValidator(_validate_non_empty)]
RawValueStr = Annotated[str, AfterValidator(_validate_raw_value)]
TablePartStr = Annotated[str, AfterValidator(_validate_table_part)]
ColumnNameStr = Annotated[str, AfterValidator(_validate_column_name)]
TableRefStr = Annotated[str, AfterValidator(_validate_table_ref)]
TimezoneStr = Annotated[str, AfterValidator(_validate_timezone)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DomainAsset(_StrictModel):
    """Report module grouping bound tables and module-scoped assets."""

    code: CodeStr
    name: NonEmptyStr
    description: str = ""
    synonyms: list[str] = Field(default_factory=list)
    table_refs: list[TableRefStr] = Field(default_factory=list)

    @model_validator(mode="after")
    def _reject_duplicate_table_refs(self) -> DomainAsset:
        seen: set[str] = set()
        duplicates: list[str] = []
        for ref in self.table_refs:
            if ref in seen and ref not in duplicates:
                duplicates.append(ref)
            seen.add(ref)
        if duplicates:
            raise ValueError(f"table_refs contains duplicates: {', '.join(duplicates)}")
        return self


class TableAsset(_StrictModel):
    """Physical table or logical view metadata."""

    datasource: TablePartStr
    table_fqn: TablePartStr
    name: NonEmptyStr
    description: str = ""
    synonyms: list[str] = Field(default_factory=list)
    category: TableCategory
    grain: str | None = None
    view_sql: NonEmptyStr | None = None
    default_filter: str | None = None
    partition_column: str | None = None
    timezone: TimezoneStr = "UTC"
    lookback_days: int = Field(default=0, ge=0)
    week_start: int = Field(default=1, ge=1, le=7)

    @property
    def table_ref(self) -> str:
        """Canonical '{datasource}:{table_fqn}' identifier."""
        return f"{self.datasource}:{self.table_fqn}"


class ColumnAsset(_StrictModel):
    """Semantic metadata for a physical column."""

    table_ref: TableRefStr
    column_name: ColumnNameStr
    name: NonEmptyStr
    description: str = ""
    synonyms: list[str] = Field(default_factory=list)
    conversion_hint: str | None = None
    additivity: Additivity | None = None
    unit: str | None = None
    data_type: str | None = None
    privacy: PrivacyLevel = "normal"
    rls_dimension: str | None = None


class ValueAnchorAsset(_StrictModel):
    """Static code-to-label mapping and common colloquial synonyms."""

    table_ref: TableRefStr
    column_name: ColumnNameStr
    raw_value: RawValueStr
    label: NonEmptyStr
    synonyms: list[str] = Field(default_factory=list)


class JoinCondition(_StrictModel):
    """Single left-to-right column equality pair in a join."""

    left_column: ColumnNameStr
    right_column: ColumnNameStr


class JoinAsset(_StrictModel):
    """Directed join edge between two tables."""

    scope: CodeStr | None = None
    left_table_ref: TableRefStr
    right_table_ref: TableRefStr
    on: list[JoinCondition] = Field(min_length=1)
    extra_condition: str | None = None
    cardinality: JoinCardinality
    note: str = ""


class MetricRoute(_StrictModel):
    """One mutually exclusive physical table route for a single-table metric."""

    table_ref: TableRefStr
    expression: NonEmptyStr
    filter: str | None = None
    dimensions: list[str] = Field(default_factory=list)
    note: str = ""


class _MetricBase(_StrictModel):
    domain_code: CodeStr
    code: CodeStr
    name: NonEmptyStr
    description: str = ""
    synonyms: list[str] = Field(default_factory=list)
    unit: str | None = None
    additivity: Additivity


class SingleMetricAsset(_MetricBase):
    """Single-table metric with one or more mutually exclusive routes."""

    kind: Literal["single"] = "single"
    routes: list[MetricRoute] = Field(min_length=1)


class CompositeMetricAsset(_MetricBase):
    """Cross-table or derived metric described by dependencies and reference SQL."""

    kind: Literal["composite"] = "composite"
    depends_on_tables: list[TableRefStr] = Field(default_factory=list)
    depends_on_metrics: list[CodeStr] = Field(default_factory=list)
    algorithm: NonEmptyStr
    reference_sql: NonEmptyStr

    @model_validator(mode="after")
    def _require_dependency(self) -> CompositeMetricAsset:
        if not self.depends_on_tables and not self.depends_on_metrics:
            raise ValueError("composite metric requires depends_on_tables or depends_on_metrics")
        return self


MetricAsset = Annotated[SingleMetricAsset | CompositeMetricAsset, Field(discriminator="kind")]


class RuleAsset(_StrictModel):
    """Business rule or colloquial filter shorthand scoped to a domain."""

    domain_code: CodeStr
    code: CodeStr
    name: NonEmptyStr
    synonyms: list[str] = Field(default_factory=list)
    description: NonEmptyStr
    sql_condition: str | None = None
    bound_table_refs: list[TableRefStr] = Field(default_factory=list)
    bound_metric_codes: list[CodeStr] = Field(default_factory=list)


class VerifiedQueryAsset(_StrictModel):
    """Human-certified golden question and SQL example."""

    domain_code: CodeStr
    code: CodeStr
    question: NonEmptyStr
    sql: NonEmptyStr
    note: str = ""


SemanticAsset = (
    DomainAsset
    | TableAsset
    | ColumnAsset
    | ValueAnchorAsset
    | JoinAsset
    | SingleMetricAsset
    | CompositeMetricAsset
    | RuleAsset
    | VerifiedQueryAsset
)

_METRIC_ADAPTER: TypeAdapter[MetricAsset] = TypeAdapter(MetricAsset)
_CODE_PREFIXES: dict[AssetType, str] = {
    AssetType.DOMAIN: "dom",
    AssetType.METRIC: "metric",
    AssetType.RULE: "rule",
    AssetType.VERIFIED_QUERY: "vq",
}


def ensure_asset_code(asset_type: AssetType, data: Mapping[str, Any]) -> dict[str, Any]:
    """Auto-generate a valid CodeStr when UI omits or leaves 'code' blank."""
    copied = dict(data)
    prefix = _CODE_PREFIXES.get(asset_type)
    if prefix is None:
        return copied
    raw_code = copied.get("code")
    if raw_code is None or (isinstance(raw_code, str) and not raw_code.strip()):
        copied["code"] = f"{prefix}_{secrets.token_hex(4)}"
    return copied


_ASSET_MODELS: dict[AssetType, type[BaseModel]] = {
    AssetType.DOMAIN: DomainAsset,
    AssetType.TABLE: TableAsset,
    AssetType.COLUMN: ColumnAsset,
    AssetType.VALUE_ANCHOR: ValueAnchorAsset,
    AssetType.JOIN: JoinAsset,
    AssetType.RULE: RuleAsset,
    AssetType.VERIFIED_QUERY: VerifiedQueryAsset,
}


def asset_type_of(asset: SemanticAsset) -> AssetType:
    """Return the AssetType corresponding to a validated asset instance."""
    if isinstance(asset, DomainAsset):
        return AssetType.DOMAIN
    if isinstance(asset, TableAsset):
        return AssetType.TABLE
    if isinstance(asset, ColumnAsset):
        return AssetType.COLUMN
    if isinstance(asset, ValueAnchorAsset):
        return AssetType.VALUE_ANCHOR
    if isinstance(asset, JoinAsset):
        return AssetType.JOIN
    if isinstance(asset, (SingleMetricAsset, CompositeMetricAsset)):
        return AssetType.METRIC
    if isinstance(asset, RuleAsset):
        return AssetType.RULE
    return AssetType.VERIFIED_QUERY


def compute_asset_key(asset: SemanticAsset) -> str:
    """Compute the canonical unique identity string for an asset."""
    if isinstance(asset, DomainAsset):
        return asset.code
    if isinstance(asset, TableAsset):
        return asset.table_ref
    if isinstance(asset, ColumnAsset):
        return f"{asset.table_ref}|{asset.column_name}"
    if isinstance(asset, ValueAnchorAsset):
        return f"{asset.table_ref}|{asset.column_name}|{asset.raw_value}"
    if isinstance(asset, JoinAsset):
        pairs = sorted((cond.left_column, cond.right_column) for cond in asset.on)
        left_cols = ",".join(left for left, _ in pairs)
        right_cols = ",".join(right for _, right in pairs)
        scope = asset.scope or "*"
        return f"{scope}|{asset.left_table_ref}({left_cols})|{asset.right_table_ref}({right_cols})"
    return f"{asset.domain_code}|{asset.code}"


def extract_scope_columns(asset: SemanticAsset) -> tuple[str | None, str | None]:
    """Return indexed (domain_code, table_ref) columns for semantic_assets.

    Join edges leave table_ref as None; both endpoints live symmetrically in JSONB.
    """
    if isinstance(asset, DomainAsset):
        return (asset.code, None)
    if isinstance(asset, (TableAsset, ColumnAsset, ValueAnchorAsset)):
        return (None, asset.table_ref)
    if isinstance(asset, JoinAsset):
        return (asset.scope, None)
    return (asset.domain_code, None)


def _strip_unknown_nested(asset_type: AssetType, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Strip unknown legacy keys at top-level and nested sub-models for snapshot reads."""
    cleaned = dict(raw)
    if asset_type is AssetType.JOIN and isinstance(cleaned.get("on"), list):
        allowed = JoinCondition.model_fields
        cleaned["on"] = [
            {k: v for k, v in item.items() if k in allowed} if isinstance(item, Mapping) else item
            for item in cleaned["on"]
        ]
    elif (
        asset_type is AssetType.METRIC
        and cleaned.get("kind") == "single"
        and isinstance(cleaned.get("routes"), list)
    ):
        allowed = MetricRoute.model_fields
        cleaned["routes"] = [
            {k: v for k, v in item.items() if k in allowed} if isinstance(item, Mapping) else item
            for item in cleaned["routes"]
        ]
    return cleaned


def validate_asset(
    asset_type: AssetType,
    data: Mapping[str, Any] | SemanticAsset,
    *,
    ignore_extra: bool = False,
) -> SemanticAsset:
    """Validate an asset payload strictly on writes or leniently on historical reads."""
    if isinstance(data, BaseModel):
        actual_type = asset_type_of(data)
        if actual_type is not asset_type:
            raise ValueError(f"expected asset_type={asset_type!r}, got {actual_type!r}")
        return data

    payload: Mapping[str, Any] = _strip_unknown_nested(asset_type, data) if ignore_extra else data
    extra: Literal["ignore", "forbid"] = "ignore" if ignore_extra else "forbid"
    if asset_type is AssetType.METRIC:
        return _METRIC_ADAPTER.validate_python(payload, extra=extra)
    model_cls = _ASSET_MODELS[asset_type]
    return model_cls.model_validate(payload, extra=extra)  # type: ignore[return-value]
