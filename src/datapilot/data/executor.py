"""End-to-end safe warehouse query executor bridging Gate-2 AST guardrails, adapters, and Gate-3."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import pymysql

from datapilot.core.errors import NotFoundError
from datapilot.data.adapters.base import CostCheckConfig, WarehouseAdapter
from datapilot.data.guardrails.models import (
    CostCheckSummary,
    GuardedQueryResult,
    GuardrailConfig,
    GuardrailContext,
)
from datapilot.data.guardrails.sql_guardrail import SqlGuardrail
from datapilot.data.guardrails.translator import ResultTranslator
from datapilot.observability import get_logger
from datapilot.semantic.probes import is_schema_drift_db_error
from datapilot.semantic.retriever import AccessScope, BlockedAssetNotice

logger = get_logger(__name__)

if TYPE_CHECKING:
    from datapilot.semantic.store import ReleaseSnapshot, SemanticAssetStore
    from datapilot.semantic.warehouse_store import WarehouseSyncStore

__all__ = [
    "DEFAULT_MAX_QUERY_ROWS",
    "MAX_QUERY_ROWS_HARD_CAP",
    "SafeQueryExecutor",
    "load_release_guardrail_context",
]

DEFAULT_MAX_QUERY_ROWS = 10_000
MAX_QUERY_ROWS_HARD_CAP = 100_000


def _extract_db_error_parts(exc: pymysql.MySQLError) -> tuple[int | None, str]:
    raw_args: tuple[Any, ...] = exc.args
    code = raw_args[0] if len(raw_args) >= 1 and isinstance(raw_args[0], int) else None
    msg = str(raw_args[1]) if len(raw_args) >= 2 else str(exc)
    return code, msg


class SafeQueryExecutor:
    """Orchestrate Gate-2 AST -> Gate-2.5 EXPLAIN -> fetch_rows -> Gate-3 translation."""

    def __init__(
        self,
        *,
        guardrail_config: GuardrailConfig | None = None,
        cost_config: CostCheckConfig | None = None,
    ) -> None:
        cfg = guardrail_config or GuardrailConfig()
        self._guardrail = SqlGuardrail(cfg)
        self._translator = ResultTranslator(cfg)
        self._cost_config = cost_config or CostCheckConfig(
            max_partitions=cfg.max_partition_span_days
        )

    @property
    def guardrail(self) -> SqlGuardrail:
        """Expose the configured SqlGuardrail instance for dry-run checks."""
        return self._guardrail

    async def execute(
        self,
        sql: str,
        context: GuardrailContext,
        adapter: WarehouseAdapter,
        *,
        max_rows: int = DEFAULT_MAX_QUERY_ROWS,
        database: str | None = None,
        catalog: str | None = None,
    ) -> GuardedQueryResult:
        """Validate, cost-check, run read-only SQL, and format the front-of-house result."""
        if not 1 <= max_rows <= MAX_QUERY_ROWS_HARD_CAP:
            raise ValueError(f"max_rows 必须在 1 到 {MAX_QUERY_ROWS_HARD_CAP} 之间")

        started = time.perf_counter()
        decision = self._guardrail.validate_and_rewrite(
            sql,
            context,
            dialect=adapter.engine_type,
            max_rows=max_rows,
        )
        if not decision.passed or decision.rewritten_sql is None:
            error_msg = "; ".join(v.message for v in decision.violations) or "SQL 未通过护栏校验"
            logger.warning(
                "sql.guardrail.blocked",
                engine=adapter.engine_type,
                database=database,
                violations=[v.code for v in decision.violations],
                error=error_msg,
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="blocked",
                original_sql=sql,
                lane=decision.lane,
                yellow_reasons=decision.yellow_reasons,
                violations=decision.violations,
                referenced_tables=decision.referenced_tables,
                error_message=error_msg,
            )

        cost_summary: CostCheckSummary | None = None
        try:
            cost_res = await adapter.check_cost(
                decision.cost_check_sql or decision.rewritten_sql,
                config=self._cost_config,
                single_row_cross_join_safe=decision.single_row_cross_join_safe,
                safe_cross_join_count=decision.safe_cross_join_count,
                database=database,
                catalog=catalog,
            )
            cost_summary = CostCheckSummary(
                passed=cost_res.passed,
                reason=cost_res.reason,
                max_hit_partitions=cost_res.max_hit_partitions,
                scanned_rows_estimate=cost_res.scanned_rows_estimate,
            )
            if not cost_res.passed:
                logger.warning(
                    "sql.cost.blocked",
                    engine=adapter.engine_type,
                    database=database,
                    reason=cost_res.reason or "EXPLAIN 物理成本预检未通过",
                    max_hit_partitions=cost_res.max_hit_partitions,
                    scanned_rows_estimate=cost_res.scanned_rows_estimate,
                    sql=sql,
                    duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
                )
                return GuardedQueryResult(
                    status="cost_blocked",
                    original_sql=sql,
                    rewritten_sql=decision.rewritten_sql,
                    lane=decision.lane,
                    yellow_reasons=decision.yellow_reasons,
                    cost_check=cost_summary,
                    referenced_tables=decision.referenced_tables,
                    error_message=cost_res.reason or "EXPLAIN 物理成本预检未通过",
                )

            fetch_limit = max_rows + 1 if decision.limit_probe_applied else max_rows
            raw_rows = await adapter.fetch_rows(
                decision.rewritten_sql,
                max_rows=fetch_limit,
                database=database,
                catalog=catalog,
            )
            is_truncated = False
            if decision.limit_probe_applied and len(raw_rows) > max_rows:
                raw_rows = raw_rows[:max_rows]
                is_truncated = True
        except pymysql.MySQLError as exc:
            err_code, err_msg = _extract_db_error_parts(exc)
            drift_suspected = is_schema_drift_db_error(
                error_code=err_code,
                error_message=err_msg,
            )
            logger.warning(
                "sql.execution.failed",
                engine=adapter.engine_type,
                database=database,
                db_error_code=err_code,
                schema_drift_suspected=drift_suspected,
                error=err_msg,
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="execution_error",
                original_sql=sql,
                rewritten_sql=decision.rewritten_sql,
                lane=decision.lane,
                yellow_reasons=decision.yellow_reasons,
                cost_check=cost_summary,
                referenced_tables=decision.referenced_tables,
                schema_drift_suspected=drift_suspected,
                error_message=err_msg,
            )
        except ValueError as exc:
            logger.warning(
                "sql.execution.failed",
                engine=adapter.engine_type,
                database=database,
                schema_drift_suspected=False,
                error=str(exc),
                sql=sql,
                duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
            return GuardedQueryResult(
                status="execution_error",
                original_sql=sql,
                rewritten_sql=decision.rewritten_sql,
                lane=decision.lane,
                yellow_reasons=decision.yellow_reasons,
                cost_check=cost_summary,
                referenced_tables=decision.referenced_tables,
                error_message=str(exc),
            )

        translated = self._translator.translate(
            decision,
            context,
            raw_rows,
            cost_check=cost_summary,
            is_truncated=is_truncated,
        )
        logger.info(
            "sql.executed",
            engine=adapter.engine_type,
            database=database,
            lane=translated.lane,
            row_count=translated.row_count,
            is_truncated=translated.is_truncated,
            referenced_tables=list(translated.referenced_tables),
            sql=sql,
            duration_ms=round((time.perf_counter() - started) * 1000.0, 2),
        )
        return translated


async def load_release_guardrail_context(
    asset_store: SemanticAssetStore,
    warehouse_store: WarehouseSyncStore,
    domain_code: str,
    *,
    access_scope: AccessScope,
    visible_table_refs: Sequence[str] | None = None,
    reference_now: datetime | None = None,
) -> tuple[GuardrailContext, ReleaseSnapshot]:
    """Load the active release package, watermarks, and open drifts into a GuardrailContext."""
    snap = await asset_store.get_active_release(domain_code)
    if snap is None:
        raise NotFoundError(f"模块 '{domain_code}' 尚未发布生效版本")
    table_refs = [tbl.table_ref for tbl in snap.package.tables]
    states = await warehouse_store.list_table_states(table_refs=table_refs)
    watermarks = {s.table_ref: s.watermark_date for s in states if s.watermark_date}
    drifts = await warehouse_store.list_drift_issues(
        domain_code=domain_code,
        include_resolved=False,
    )
    blocked = [
        BlockedAssetNotice(
            asset_type=d.asset_type,
            asset_key=d.asset_key,
            table_ref=d.table_ref,
            column_name=d.column_name,
            drift_kind=d.drift_kind,
            detail=d.detail,
        )
        for d in drifts
    ]
    ctx = GuardrailContext.from_release_package(
        snap.package,
        access_scope=access_scope,
        visible_table_refs=visible_table_refs,
        watermarks=watermarks,
        blocked_assets=blocked,
        reference_now=reference_now,
    )
    return ctx, snap
