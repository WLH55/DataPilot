"""Engine-agnostic data contracts for SQL guardrails and front-of-house translation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    JoinAsset,
    MetricAsset,
    TableAsset,
    ValueAnchorAsset,
    compute_asset_key,
)
from datapilot.semantic.release import ReleasePackage
from datapilot.semantic.retriever import (
    AccessScope,
    BlockedAssetNotice,
    RetrievalResult,
    TableExpandResult,
)

GuardrailLane = Literal["green", "yellow"]
ColumnSourceKind = Literal["metric", "column", "derived"]
ExecutionStatus = Literal["ok", "blocked", "cost_blocked", "execution_error"]
FreshnessNoticeKind = Literal["beyond_watermark", "within_lookback"]

__all__ = [
    "ColumnDisplayMeta",
    "ColumnLineage",
    "ColumnSourceKind",
    "CostCheckSummary",
    "EmptyResultSuggestion",
    "ExecutionStatus",
    "FreshnessNotice",
    "FreshnessNoticeKind",
    "GuardrailConfig",
    "GuardrailContext",
    "GuardrailDecision",
    "GuardrailLane",
    "GuardrailViolation",
    "GuardedQueryResult",
    "QueryDateRange",
    "WhereLiteralCondition",
]


@dataclass(frozen=True, slots=True)
class GuardrailConfig:
    """Configurable safety thresholds for AST guardrails and front-of-house formatting."""

    max_partition_span_days: int = 366
    forbid_external_catalog: bool = True
    empty_suggestion_cutoff: float = 0.45
    empty_suggestion_limit: int = 3


@dataclass(frozen=True, slots=True)
class GuardrailViolation:
    """Single deterministic guardrail violation with actionable feedback for rewrite."""

    code: str
    gate: str
    message: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class QueryDateRange:
    """Static date filter interval extracted for a partitioned table in a query."""

    table_ref: str
    partition_column: str
    start_date: date | None = None
    end_date: date | None = None
    is_single_day: bool = False


@dataclass(frozen=True, slots=True)
class ColumnLineage:
    """AST-derived provenance for one outer SELECT projection column."""

    output_name: str
    output_index: int
    source_kind: ColumnSourceKind
    metric_code: str | None = None
    direct_table_ref: str | None = None
    direct_column_name: str | None = None
    referenced_columns: tuple[tuple[str, str], ...] = ()
    is_masked: bool = False


@dataclass(frozen=True, slots=True)
class WhereLiteralCondition:
    """Column-to-literal equality/IN predicate extracted from WHERE for empty-result hints."""

    table_ref: str
    column_name: str
    raw_values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GuardrailDecision:
    """Output of Gate-2 AST validation and RLS/view_sql subquery rewriting."""

    passed: bool
    original_sql: str
    rewritten_sql: str | None = None
    lane: GuardrailLane = "green"
    yellow_reasons: tuple[str, ...] = ()
    violations: tuple[GuardrailViolation, ...] = ()
    referenced_tables: tuple[str, ...] = ()
    date_ranges: tuple[QueryDateRange, ...] = ()
    column_lineages: tuple[ColumnLineage, ...] = ()
    where_literals: tuple[WhereLiteralCondition, ...] = ()
    single_row_cross_join_safe: bool = False
    safe_cross_join_count: int = 0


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


@dataclass(frozen=True, slots=True)
class FreshnessNotice:
    """Freshness warning emitted when query dates exceed watermark or enter lookback window."""

    table_ref: str
    table_name: str
    kind: FreshnessNoticeKind
    watermark_date: str | None
    lookback_days: int
    message: str


@dataclass(frozen=True, slots=True)
class EmptyResultSuggestion:
    """Closest registered value-anchor suggestion when a query returns zero rows."""

    table_ref: str
    column_name: str
    entered_value: str
    candidates: tuple[tuple[str, str], ...]
    message: str


@dataclass(frozen=True, slots=True)
class CostCheckSummary:
    """Engine-agnostic summary of Gate-2.5 EXPLAIN cost pre-check."""

    passed: bool
    reason: str | None = None
    max_hit_partitions: int | None = None
    scanned_rows_estimate: int | None = None


@dataclass(frozen=True, slots=True)
class GuardedQueryResult:
    """End-to-end result emitted by SafeQueryExecutor and ResultTranslator."""

    status: ExecutionStatus
    original_sql: str
    rewritten_sql: str | None = None
    lane: GuardrailLane = "green"
    yellow_reasons: tuple[str, ...] = ()
    violations: tuple[GuardrailViolation, ...] = ()
    cost_check: CostCheckSummary | None = None
    columns: tuple[ColumnDisplayMeta, ...] = ()
    rows: tuple[dict[str, Any], ...] = ()
    display_rows: tuple[dict[str, str | None], ...] = ()
    row_count: int = 0
    freshness_notices: tuple[FreshnessNotice, ...] = ()
    empty_result_suggestions: tuple[EmptyResultSuggestion, ...] = ()
    referenced_tables: tuple[str, ...] = ()
    schema_drift_suspected: bool = False
    error_message: str | None = None


def _index_blocked_assets(
    notices: Sequence[BlockedAssetNotice],
) -> tuple[dict[str, BlockedAssetNotice], dict[tuple[str, str], BlockedAssetNotice]]:
    blocked_tables: dict[str, BlockedAssetNotice] = {}
    blocked_columns: dict[tuple[str, str], BlockedAssetNotice] = {}
    for notice in notices:
        if notice.asset_type is AssetType.TABLE or notice.column_name is None:
            if notice.asset_type is AssetType.TABLE:
                blocked_tables[notice.table_ref] = notice
        else:
            blocked_columns[(notice.table_ref, notice.column_name.casefold())] = notice
    return blocked_tables, blocked_columns


def _merge_anchor_list(
    existing: Sequence[ValueAnchorAsset],
    incoming: Sequence[ValueAnchorAsset],
) -> tuple[ValueAnchorAsset, ...]:
    merged: dict[str, ValueAnchorAsset] = {compute_asset_key(item): item for item in existing}
    for item in incoming:
        merged[compute_asset_key(item)] = item
    return tuple(merged.values())


@dataclass(frozen=True, slots=True)
class GuardrailContext:
    """Incremental Gate-1 visibility and semantic snapshot consumed by Gate 2 and Gate 3."""

    access_scope: AccessScope
    domain_code: str | None = None
    tables: dict[str, TableAsset] = field(default_factory=dict)
    allowed_columns_by_table: dict[str, dict[str, ColumnAsset]] = field(default_factory=dict)
    restricted_columns_by_table: dict[str, dict[str, ColumnAsset]] = field(default_factory=dict)
    joins: dict[str, JoinAsset] = field(default_factory=dict)
    metrics_by_code: dict[str, MetricAsset] = field(default_factory=dict)
    value_anchors_by_col: dict[tuple[str, str], tuple[ValueAnchorAsset, ...]] = field(
        default_factory=dict
    )
    watermarks: dict[str, str] = field(default_factory=dict)
    blocked_tables: dict[str, BlockedAssetNotice] = field(default_factory=dict)
    blocked_columns: dict[tuple[str, str], BlockedAssetNotice] = field(default_factory=dict)
    reference_now: datetime | None = None

    @classmethod
    def from_retrieval(
        cls,
        result: RetrievalResult,
        *,
        access_scope: AccessScope,
        reference_now: datetime | None = None,
    ) -> GuardrailContext:
        """Build an initial GuardrailContext from a Gate-1 RetrievalResult."""
        base = cls(
            access_scope=access_scope,
            domain_code=result.domain.code if result.domain is not None else None,
            reference_now=reference_now,
        )
        return base.merge_retrieval(result)

    @classmethod
    def from_release_package(
        cls,
        package: ReleasePackage,
        *,
        access_scope: AccessScope,
        visible_table_refs: Sequence[str] | None = None,
        watermarks: Mapping[str, str] | None = None,
        blocked_assets: Sequence[BlockedAssetNotice] = (),
        reference_now: datetime | None = None,
    ) -> GuardrailContext:
        """Build a GuardrailContext directly from a ReleasePackage (for CLI and offline tests)."""
        visible_set = set(visible_table_refs) if visible_table_refs is not None else None
        blocked_tables, blocked_columns = _index_blocked_assets(blocked_assets)

        tables: dict[str, TableAsset] = {}
        for tbl in package.tables:
            ref = tbl.table_ref
            if not access_scope.allows_table(ref):
                continue
            if visible_set is not None and ref not in visible_set:
                continue
            if ref in blocked_tables:
                continue
            tables[ref] = tbl

        allowed_cols: dict[str, dict[str, ColumnAsset]] = {ref: {} for ref in tables}
        restricted_cols: dict[str, dict[str, ColumnAsset]] = {ref: {} for ref in tables}
        for col in package.columns:
            ref = col.table_ref
            if ref not in tables:
                continue
            col_cf = col.column_name.casefold()
            if (ref, col_cf) in blocked_columns:
                restricted_cols[ref][col_cf] = col
                continue
            if access_scope.allows_column(col):
                allowed_cols[ref][col_cf] = col
            else:
                restricted_cols[ref][col_cf] = col

        joins: dict[str, JoinAsset] = {}
        for join in package.joins:
            if join.left_table_ref in tables and join.right_table_ref in tables:
                joins[compute_asset_key(join)] = join

        metrics_by_code = {metric.code: metric for metric in package.metrics}

        anchors_by_col: dict[tuple[str, str], list[ValueAnchorAsset]] = {}
        for anchor in package.value_anchors:
            ref = anchor.table_ref
            col_cf = anchor.column_name.casefold()
            if ref in allowed_cols and col_cf in allowed_cols[ref]:
                anchors_by_col.setdefault((ref, col_cf), []).append(anchor)

        wm_map = {
            ref: val for ref, val in (watermarks or {}).items() if ref in tables and val.strip()
        }
        return cls(
            access_scope=access_scope,
            domain_code=package.domain.code,
            tables=tables,
            allowed_columns_by_table=allowed_cols,
            restricted_columns_by_table=restricted_cols,
            joins=joins,
            metrics_by_code=metrics_by_code,
            value_anchors_by_col={k: tuple(v) for k, v in anchors_by_col.items()},
            watermarks=wm_map,
            blocked_tables=blocked_tables,
            blocked_columns=blocked_columns,
            reference_now=reference_now,
        )

    def merge_retrieval(self, result: RetrievalResult) -> GuardrailContext:
        """Return a new GuardrailContext merging another retrieve_context result."""
        tables = dict(self.tables)
        allowed_cols = {k: dict(v) for k, v in self.allowed_columns_by_table.items()}
        restricted_cols = {k: dict(v) for k, v in self.restricted_columns_by_table.items()}
        joins = dict(self.joins)
        metrics = dict(self.metrics_by_code)
        anchors = dict(self.value_anchors_by_col)
        watermarks = dict(self.watermarks)
        blocked_tables = dict(self.blocked_tables)
        blocked_columns = dict(self.blocked_columns)

        new_bt, new_bc = _index_blocked_assets(result.blocked_assets)
        blocked_tables.update(new_bt)
        blocked_columns.update(new_bc)
        for blocked_ref in new_bt:
            tables.pop(blocked_ref, None)
            allowed_cols.pop(blocked_ref, None)
            restricted_cols.pop(blocked_ref, None)

        for tv in result.tables:
            ref = tv.table.table_ref
            if not self.access_scope.allows_table(ref) or ref in blocked_tables:
                continue
            tables[ref] = tv.table
            col_map = allowed_cols.setdefault(ref, {})
            rest_map = restricted_cols.setdefault(ref, {})
            for col in tv.columns:
                col_cf = col.column_name.casefold()
                if (ref, col_cf) in blocked_columns:
                    rest_map[col_cf] = col
                    col_map.pop(col_cf, None)
                    continue
                if self.access_scope.allows_column(col):
                    col_map[col_cf] = col
                else:
                    rest_map[col_cf] = col
            for rls_col in tv.rls_columns:
                col_cf = rls_col.column_name.casefold()
                if col_cf not in col_map:
                    rest_map[col_cf] = rls_col
            if tv.watermark_date:
                watermarks[ref] = tv.watermark_date

        for join in result.joins:
            joins[compute_asset_key(join)] = join
        for path_group in result.fallback_join_paths:
            for path in path_group.paths:
                for edge in path.edges:
                    joins[compute_asset_key(edge)] = edge

        for metric in result.metrics:
            metrics[metric.code] = metric

        for matched in result.value_anchors:
            anchor = ValueAnchorAsset(
                table_ref=matched.table_ref,
                column_name=matched.column_name,
                raw_value=matched.raw_value,
                label=matched.label,
            )
            key = (anchor.table_ref, anchor.column_name.casefold())
            anchors[key] = _merge_anchor_list(anchors.get(key, ()), (anchor,))

        domain_code = self.domain_code or (
            result.domain.code if result.domain is not None else None
        )
        return GuardrailContext(
            access_scope=self.access_scope,
            domain_code=domain_code,
            tables=tables,
            allowed_columns_by_table=allowed_cols,
            restricted_columns_by_table=restricted_cols,
            joins=joins,
            metrics_by_code=metrics,
            value_anchors_by_col=anchors,
            watermarks=watermarks,
            blocked_tables=blocked_tables,
            blocked_columns=blocked_columns,
            reference_now=self.reference_now,
        )

    def merge_expand(self, expanded: TableExpandResult) -> GuardrailContext:
        """Return a new GuardrailContext merging a book-flipping expand_table result."""
        tables = dict(self.tables)
        allowed_cols = {k: dict(v) for k, v in self.allowed_columns_by_table.items()}
        restricted_cols = {k: dict(v) for k, v in self.restricted_columns_by_table.items()}
        joins = dict(self.joins)
        anchors = dict(self.value_anchors_by_col)
        watermarks = dict(self.watermarks)
        blocked_tables = dict(self.blocked_tables)
        blocked_columns = dict(self.blocked_columns)

        new_bt, new_bc = _index_blocked_assets(expanded.blocked_assets)
        blocked_tables.update(new_bt)
        blocked_columns.update(new_bc)
        for blocked_ref in new_bt:
            tables.pop(blocked_ref, None)
            allowed_cols.pop(blocked_ref, None)
            restricted_cols.pop(blocked_ref, None)

        tv = expanded.table_view
        ref = tv.table.table_ref
        if self.access_scope.allows_table(ref) and ref not in blocked_tables:
            tables[ref] = tv.table
            col_map = allowed_cols.setdefault(ref, {})
            rest_map = restricted_cols.setdefault(ref, {})
            for col in tv.columns:
                col_cf = col.column_name.casefold()
                if (ref, col_cf) in blocked_columns:
                    rest_map[col_cf] = col
                    col_map.pop(col_cf, None)
                    continue
                if self.access_scope.allows_column(col):
                    col_map[col_cf] = col
                else:
                    rest_map[col_cf] = col
            for rls_col in tv.rls_columns:
                col_cf = rls_col.column_name.casefold()
                if col_cf not in col_map:
                    rest_map[col_cf] = rls_col
            if tv.watermark_date:
                watermarks[ref] = tv.watermark_date

        for join in expanded.direct_joins:
            joins[compute_asset_key(join)] = join

        for anchor in expanded.value_anchors:
            key = (anchor.table_ref, anchor.column_name.casefold())
            anchors[key] = _merge_anchor_list(anchors.get(key, ()), (anchor,))

        return GuardrailContext(
            access_scope=self.access_scope,
            domain_code=self.domain_code or expanded.domain_code,
            tables=tables,
            allowed_columns_by_table=allowed_cols,
            restricted_columns_by_table=restricted_cols,
            joins=joins,
            metrics_by_code=dict(self.metrics_by_code),
            value_anchors_by_col=anchors,
            watermarks=watermarks,
            blocked_tables=blocked_tables,
            blocked_columns=blocked_columns,
            reference_now=self.reference_now,
        )
