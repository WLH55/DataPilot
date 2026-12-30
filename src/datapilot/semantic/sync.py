"""Pure metadata sync planning, fingerprinting, grain drafting, and watermark formatting."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from datapilot.data.adapters.base import (
    KeyModel,
    PhysicalColumnInfo,
    PhysicalTableSchema,
)
from datapilot.semantic.assets import (
    AssetStatus,
    ColumnAsset,
    TableAsset,
    TableCategory,
    compute_asset_key,
)


@dataclass(frozen=True, slots=True)
class TableStateSnapshot:
    """Machine-probed table state persisted in warehouse_table_states."""

    table_ref: str
    schema_fingerprint: str
    columns_snapshot: tuple[PhysicalColumnInfo, ...]
    key_model: KeyModel | None
    suggested_grain: str | None
    watermark_date: str | None = None
    schema_synced_at: datetime | None = None
    watermark_checked_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ColumnTypeChange:
    """Physical column data type change between prior and live snapshots."""

    column_name: str
    old_type: str
    new_type: str


@dataclass(frozen=True, slots=True)
class TableSyncDiff:
    """Computed preview/execution plan for one physical warehouse table."""

    table_ref: str
    state_snapshot: TableStateSnapshot
    fingerprint_changed: bool
    draft_table: TableAsset | None
    draft_columns: tuple[ColumnAsset, ...]
    columns_to_disable: tuple[str, ...]
    preserved_column_count: int
    added_physical_columns: tuple[str, ...]
    dropped_physical_columns: tuple[str, ...]
    type_changed_columns: tuple[ColumnTypeChange, ...]


@dataclass(frozen=True, slots=True)
class SyncPlan:
    """Aggregated preview/execution plan for a warehouse metadata sync run."""

    datasource_code: str
    database_name: str
    tables: tuple[TableSyncDiff, ...] = ()

    @property
    def created_tables(self) -> tuple[TableAsset, ...]:
        """All newly drafted TableAssets."""
        return tuple(diff.draft_table for diff in self.tables if diff.draft_table is not None)

    @property
    def created_columns(self) -> tuple[ColumnAsset, ...]:
        """All newly drafted ColumnAssets."""
        return tuple(col for diff in self.tables for col in diff.draft_columns)

    @property
    def columns_to_disable(self) -> tuple[str, ...]:
        """All active ColumnAsset keys that disappeared from live warehouse tables."""
        return tuple(key for diff in self.tables for key in diff.columns_to_disable)


@dataclass(frozen=True, slots=True)
class WatermarkProbeResult:
    """Outcome of probing latest partition date for one TableAsset."""

    table_ref: str
    partition_column: str | None
    watermark_date: str | None
    skipped: bool = False


def compute_schema_fingerprint(columns: Sequence[PhysicalColumnInfo]) -> str:
    """Compute a deterministic SHA-256 fingerprint over ordered (column_name, data_type) pairs."""
    normalized = sorted(
        (col.column_name.casefold(), col.data_type.strip().casefold()) for col in columns
    )
    payload = json.dumps(normalized, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def build_suggested_grain(key_model: KeyModel, key_columns: Sequence[str]) -> str | None:
    """Generate a plain-Chinese grain draft for composite unique/aggregate/primary keys."""
    if len(key_columns) < 2:
        return None
    joined = ", ".join(key_columns)
    if key_model == "UNIQUE_KEY":
        return f"复合唯一键: {joined}"
    if key_model == "AGGREGATE_KEY":
        return f"聚合维度键: {joined}"
    if key_model == "PRIMARY_KEY":
        return f"复合主键: {joined}"
    return None


def format_watermark_value(raw: Any) -> str | None:
    """Normalize a MAX(partition_column) result to a clean date/partition string."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date().isoformat()
    if isinstance(raw, date):
        return raw.isoformat()
    cleaned = str(raw).strip()
    return cleaned if cleaned else None


def _clean_text(value: str) -> str:
    return " ".join(value.strip().split())


def _normalize_label(value: str) -> str:
    return _clean_text(value).casefold()


def plan_table_sync(
    *,
    datasource_code: str,
    database_name: str,
    physical_tables: Sequence[PhysicalTableSchema],
    existing_states: Mapping[str, TableStateSnapshot],
    existing_tables: Mapping[str, tuple[TableAsset, AssetStatus]],
    existing_columns: Mapping[str, Mapping[str, tuple[ColumnAsset, AssetStatus]]],
) -> SyncPlan:
    """Compute machine state updates and human-safe draft/disable diffs without mutating DB."""
    diffs: list[TableSyncDiff] = []
    for schema in sorted(physical_tables, key=lambda item: item.table_name):
        table_fqn = f"{schema.database_name}.{schema.table_name}"
        table_ref = f"{datasource_code}:{table_fqn}"
        fingerprint = compute_schema_fingerprint(schema.columns)
        suggested_grain = build_suggested_grain(schema.key_model, schema.key_columns)

        prev_state = existing_states.get(table_ref)
        state_snapshot = TableStateSnapshot(
            table_ref=table_ref,
            schema_fingerprint=fingerprint,
            columns_snapshot=schema.columns,
            key_model=schema.key_model,
            suggested_grain=suggested_grain,
            watermark_date=prev_state.watermark_date if prev_state is not None else None,
            watermark_checked_at=(
                prev_state.watermark_checked_at if prev_state is not None else None
            ),
        )
        fingerprint_changed = prev_state is None or prev_state.schema_fingerprint != fingerprint

        added_phys: list[str] = []
        dropped_phys: list[str] = []
        type_changes: list[ColumnTypeChange] = []
        if prev_state is not None:
            prev_cols = {c.column_name.casefold(): c for c in prev_state.columns_snapshot}
            live_cols_map = {c.column_name.casefold(): c for c in schema.columns}
            for col in schema.columns:
                cf = col.column_name.casefold()
                old = prev_cols.get(cf)
                if old is None:
                    added_phys.append(col.column_name)
                elif old.data_type.strip().casefold() != col.data_type.strip().casefold():
                    type_changes.append(
                        ColumnTypeChange(
                            column_name=col.column_name,
                            old_type=old.data_type,
                            new_type=col.data_type,
                        )
                    )
            for cf, old in prev_cols.items():
                if cf not in live_cols_map:
                    dropped_phys.append(old.column_name)

        existing_table_entry = existing_tables.get(table_ref)
        draft_table: TableAsset | None = None
        if existing_table_entry is None:
            cleaned_table_comment = _clean_text(schema.comment)
            category: TableCategory = "business" if schema.partition_column else "dictionary"
            draft_table = TableAsset(
                datasource=datasource_code,
                table_fqn=table_fqn,
                name=cleaned_table_comment or schema.table_name,
                description=cleaned_table_comment,
                category=category,
                grain=suggested_grain,
                partition_column=schema.partition_column,
            )

        is_logical_view = (
            existing_table_entry is not None and existing_table_entry[0].view_sql is not None
        )
        table_existing_cols = existing_columns.get(table_ref, {})

        draft_columns: list[ColumnAsset] = []
        columns_to_disable: list[str] = []
        preserved_count = 0

        if not is_logical_view:
            # Count every live column's base display candidate (comment or physical name)
            # so a commented column cannot collide with another column's comment or physical name.
            candidate_counts = Counter(
                _normalize_label(col.db_comment) or _normalize_label(col.column_name)
                for col in schema.columns
            )
            used_names: set[str] = set()
            for existing_col, _status in table_existing_cols.values():
                used_names.add(_normalize_label(existing_col.name))
                for syn in existing_col.synonyms:
                    norm_syn = _normalize_label(syn)
                    if norm_syn:
                        used_names.add(norm_syn)

            live_col_names_cf = {col.column_name.casefold() for col in schema.columns}
            for col in schema.columns:
                if col.column_name.casefold() in table_existing_cols:
                    preserved_count += 1
                    continue
                cleaned_comment = _clean_text(col.db_comment)
                norm_comment = _normalize_label(cleaned_comment)
                if (
                    cleaned_comment
                    and candidate_counts[norm_comment] == 1
                    and norm_comment not in used_names
                ):
                    col_display_name = cleaned_comment
                elif cleaned_comment:
                    col_display_name = f"{cleaned_comment} ({col.column_name})"
                else:
                    col_display_name = col.column_name
                used_names.add(_normalize_label(col_display_name))
                draft_columns.append(
                    ColumnAsset(
                        table_ref=table_ref,
                        column_name=col.column_name,
                        name=col_display_name,
                        description=cleaned_comment,
                        data_type=col.data_type,
                        privacy="normal",
                    )
                )

            for col_name_cf, (existing_col, status) in sorted(table_existing_cols.items()):
                if col_name_cf not in live_col_names_cf and status == "active":
                    columns_to_disable.append(compute_asset_key(existing_col))

        diffs.append(
            TableSyncDiff(
                table_ref=table_ref,
                state_snapshot=state_snapshot,
                fingerprint_changed=fingerprint_changed,
                draft_table=draft_table,
                draft_columns=tuple(draft_columns),
                columns_to_disable=tuple(columns_to_disable),
                preserved_column_count=preserved_count,
                added_physical_columns=tuple(added_phys),
                dropped_physical_columns=tuple(dropped_phys),
                type_changed_columns=tuple(type_changes),
            )
        )

    return SyncPlan(
        datasource_code=datasource_code,
        database_name=database_name,
        tables=tuple(diffs),
    )
