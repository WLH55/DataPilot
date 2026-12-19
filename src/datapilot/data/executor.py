"""Unbypassable Layer 2 data execution orchestrator."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from datapilot.core.contracts import Additivity, DataObjectMeta
from datapilot.core.errors import FailClosedError, RecoverableToolError
from datapilot.data.adapters import CostCheckResult, WarehouseAdapter
from datapilot.data.duckdb_engine import DuckDBEngine
from datapilot.data.guardrails import (
    GuardrailContext,
    GuardrailResult,
    SqlCacheEntry,
    TableGuardrailSpec,
    validate_and_rewrite_sql,
    validate_cached_sql,
)
from datapilot.data.post_gates import (
    DualOutputPreview,
    NumberGroundingReport,
    ZeroRowProbeResult,
    build_dual_output,
    build_zero_row_probes,
    check_select_null_cheat,
    format_grounded_fallback_summary,
    verify_answer_numbers,
)
from datapilot.data.storage import ParquetStore

_ADDITIVITY_PRECEDENCE: dict[Additivity, int] = {
    Additivity.NONE: 0,
    Additivity.ADDITIVE: 1,
    Additivity.SEMI_ADDITIVE: 2,
    Additivity.NON_ADDITIVE: 3,
}


@dataclass(frozen=True, slots=True)
class WarehouseExecutionResult:
    """End-to-end result of a guarded, cost-checked, persisted warehouse query."""

    meta: DataObjectMeta
    preview: DualOutputPreview
    guardrail: GuardrailResult
    cost_check: CostCheckResult
    zero_row_probes: tuple[ZeroRowProbeResult, ...] = ()
    elapsed_ms: float = 0.0


@dataclass(frozen=True, slots=True)
class DuckDBExecutionResult:
    """End-to-end result of a stateless DuckDB secondary analytics query."""

    meta: DataObjectMeta
    preview: DualOutputPreview


def _lookup_table_spec(table_fqn: str, ctx: GuardrailContext) -> TableGuardrailSpec | None:
    return ctx.table_specs.get(table_fqn) or ctx.table_specs.get(table_fqn.rsplit(".", 1)[-1])


def _merge_column_additivity(
    referenced_tables: Sequence[str],
    ctx: GuardrailContext,
    override: Mapping[str, Additivity] | None,
) -> dict[str, Additivity]:
    merged: dict[str, Additivity] = {}
    for table in referenced_tables:
        spec = _lookup_table_spec(table, ctx)
        if spec is None:
            continue
        for col, additivity in spec.column_additivity.items():
            prev = merged.get(col)
            if prev is None or _ADDITIVITY_PRECEDENCE[additivity] > _ADDITIVITY_PRECEDENCE[prev]:
                merged[col] = additivity
    if override:
        for col, additivity in override.items():
            lowered = col.lower()
            merged[lowered] = additivity
            if col != lowered:
                merged[col] = additivity
    return merged


def _collect_pii_columns(referenced_tables: Sequence[str], ctx: GuardrailContext) -> frozenset[str]:
    pii: set[str] = set()
    for table in referenced_tables:
        grant = ctx.user_context.get_table_grant(table)
        if grant is not None:
            pii.update(grant.pii_columns)
    return frozenset(pii)


def _collect_preserve_columns(
    referenced_tables: Sequence[str], ctx: GuardrailContext
) -> frozenset[str]:
    preserve: set[str] = set()
    for table in referenced_tables:
        spec = _lookup_table_spec(table, ctx)
        if spec is None:
            continue
        if spec.partition_column is not None:
            preserve.add(spec.partition_column)
        for rf in spec.required_filters:
            preserve.add(rf.column)
    return frozenset(preserve)


class DataExecutor:
    """Thin Layer 2 orchestrator enforcing guardrails, cost checks, Parquet, DuckDB, and gates."""

    def __init__(
        self,
        store: ParquetStore,
        duckdb_engine: DuckDBEngine | None = None,
    ) -> None:
        self._store = store
        self._duckdb = duckdb_engine if duckdb_engine is not None else DuckDBEngine(store)

    @property
    def store(self) -> ParquetStore:
        return self._store

    @property
    def duckdb_engine(self) -> DuckDBEngine:
        return self._duckdb

    async def _run_zero_row_probes(
        self,
        safe_sql: str,
        referenced_tables: Sequence[str],
        adapter: WarehouseAdapter,
        ctx: GuardrailContext,
        *,
        max_probes: int,
    ) -> tuple[ZeroRowProbeResult, ...]:
        preserve = _collect_preserve_columns(referenced_tables, ctx)
        probe_specs = build_zero_row_probes(
            safe_sql,
            ctx.dialect,
            max_probes=max_probes,
            preserve_columns=preserve,
        )
        results: list[ZeroRowProbeResult] = []
        for spec in probe_specs:
            try:
                probe_guardrail = validate_and_rewrite_sql(spec.probe_sql, ctx)
                probe_raw = await adapter.execute_query(probe_guardrail.safe_sql, max_rows=1)
            except RecoverableToolError:
                continue
            results.append(
                ZeroRowProbeResult(predicate_sql=spec.predicate_sql, matched=bool(probe_raw.rows))
            )
        return tuple(results)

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
    ) -> WarehouseExecutionResult:
        """Execute read-only warehouse SQL through the unbypassable security and storage chain."""
        if ctx.dialect != adapter.dialect.strip().lower():
            raise FailClosedError(
                "DIALECT_MISMATCH",
                f"GuardrailContext dialect '{ctx.dialect}' does not match "
                f"adapter dialect '{adapter.dialect}'.",
                details={"ctx_dialect": ctx.dialect, "adapter_dialect": adapter.dialect},
            )
        if cached_entry is not None:
            if sql.strip() and sql.strip() != cached_entry.sql:
                raise FailClosedError(
                    "SQL_CACHE_PAYLOAD_MISMATCH",
                    "Provided SQL does not match SqlCacheEntry.sql.",
                )
            guardrail = validate_cached_sql(cached_entry, ctx)
        else:
            guardrail = validate_and_rewrite_sql(sql, ctx)
        cost_check = await adapter.check_cost(guardrail.safe_sql)
        if not cost_check.allowed:
            raise RecoverableToolError(
                "COST_CHECK_REJECTED",
                cost_check.summary or "Warehouse adapter cost check rejected query.",
                details={"dialect": adapter.dialect},
            )
        raw = await adapter.execute_query(guardrail.safe_sql, max_rows=max_rows)
        check_select_null_cheat(guardrail.safe_sql, ctx.dialect, raw.rows)
        effective_obj_id = obj_id if obj_id is not None else f"wh_{uuid.uuid4().hex[:12]}"
        merged_additivity = _merge_column_additivity(
            guardrail.referenced_tables, ctx, column_additivity
        )
        meta = self._store.write_rows(
            effective_obj_id,
            columns=raw.columns,
            rows=raw.rows,
            source_kind="warehouse",
            filter_signature=(
                filter_signature if filter_signature is not None else guardrail.cache_key
            ),
            column_additivity=merged_additivity or None,
        )
        preview = build_dual_output(
            meta,
            raw.rows,
            max_rows=preview_max_rows,
            max_cell_chars=preview_max_cell_chars,
            max_total_chars=preview_max_total_chars,
            pii_columns=_collect_pii_columns(guardrail.referenced_tables, ctx),
        )
        probes: tuple[ZeroRowProbeResult, ...] = ()
        if meta.row_count == 0 and enable_zero_row_probes and max_zero_row_probes > 0:
            probes = await self._run_zero_row_probes(
                guardrail.safe_sql,
                guardrail.referenced_tables,
                adapter,
                ctx,
                max_probes=max_zero_row_probes,
            )
        return WarehouseExecutionResult(
            meta=meta,
            preview=preview,
            guardrail=guardrail,
            cost_check=cost_check,
            zero_row_probes=probes,
            elapsed_ms=raw.elapsed_ms,
        )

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
    ) -> DuckDBExecutionResult:
        """Execute stateless DuckDB secondary analytics and return persisted meta + preview."""
        effective_obj_id = (
            output_obj_id if output_obj_id is not None else f"duck_{uuid.uuid4().hex[:12]}"
        )
        meta = self._duckdb.run_sql(
            sql,
            objects,
            output_obj_id=effective_obj_id,
            filter_signature=filter_signature,
            column_additivity=column_additivity,
        )
        preview_rows = self._store.read_rows(meta, limit=preview_max_rows)
        rows_for_null_check = preview_rows
        if meta.row_count > len(preview_rows) and (
            not preview_rows or all(val is None for row in preview_rows for val in row.values())
        ):
            rows_for_null_check = self._store.read_rows(meta)
        check_select_null_cheat(sql, "duckdb", rows_for_null_check)
        preview = build_dual_output(
            meta,
            preview_rows,
            max_rows=preview_max_rows,
            max_cell_chars=preview_max_cell_chars,
            max_total_chars=preview_max_total_chars,
            pii_columns=pii_columns,
        )
        return DuckDBExecutionResult(meta=meta, preview=preview)

    def verify_answer_numbers(
        self,
        answer_text: str,
        objects: Sequence[DataObjectMeta],
        *,
        abs_tol: float = 0.02,
        rel_tol: float = 0.005,
    ) -> NumberGroundingReport:
        """Run deterministic 0-Token number grounding against stored Parquet objects."""
        return verify_answer_numbers(
            answer_text,
            objects,
            self._store,
            abs_tol=abs_tol,
            rel_tol=rel_tol,
        )

    def format_grounded_fallback_summary(
        self,
        objects: Sequence[DataObjectMeta],
        *,
        max_rows: int = 10,
    ) -> str:
        """Render a deterministic fallback markdown table from stored Parquet values."""
        return format_grounded_fallback_summary(objects, self._store, max_rows=max_rows)
