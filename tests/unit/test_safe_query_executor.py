"""Offline unit tests for SafeQueryExecutor configurable ceiling and LIMIT+1 truncation probing."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import sqlglot
from sqlglot import exp

from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import GuardrailContext
from datapilot.semantic.assets import ColumnAsset, DomainAsset, TableAsset
from datapilot.semantic.release import AssetRecord, build_release_package
from datapilot.semantic.retriever import AccessScope

ADS_REF = "mysql_main:tianji_bi.ads_daily"
FIXED_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _make_ctx() -> GuardrailContext:
    domain = DomainAsset(code="realtime", name="实时投放", table_refs=[ADS_REF])
    tbl = TableAsset(
        datasource="mysql_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    cols = [
        ColumnAsset(table_ref=ADS_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(table_ref=ADS_REF, column_name="country_code", name="国家"),
        ColumnAsset(
            table_ref=ADS_REF,
            column_name="cost_micros",
            name="消耗",
            additivity="additive",
        ),
    ]
    pkg = build_release_package(
        "realtime",
        [AssetRecord(domain), AssetRecord(tbl), *(AssetRecord(c) for c in cols)],
    )
    return GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(rls_bypass=True),
        reference_now=FIXED_NOW,
    )


class _RecordingAdapter(WarehouseAdapter):
    engine_type = "mysql"

    def __init__(self, total_matched_rows: int) -> None:
        super().__init__(
            DatasourceConnectionConfig(
                engine="mysql",
                host="127.0.0.1",
                port=13306,
                database_name="tianji_bi",
                username="root",
                password="",
            )
        )
        self._total = total_matched_rows
        self.last_cost_sql: str | None = None
        self.last_sql: str | None = None
        self.last_fetch_max_rows: int | None = None

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        return None

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        return database or self._config.database_name

    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        return []

    def _check_cost_sync(
        self,
        database: str,
        safe_sql: str,
        config: CostCheckConfig,
        *,
        single_row_cross_join_safe: bool,
        safe_cross_join_count: int | None = None,
    ) -> CostCheckResult:
        del database, config, single_row_cross_join_safe, safe_cross_join_count
        self.last_cost_sql = safe_sql
        return CostCheckResult(passed=True, scanned_rows_estimate=self._total)

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        del params, database, catalog
        self.last_sql = sql
        self.last_fetch_max_rows = max_rows
        tree = sqlglot.parse_one(sql, read="mysql")
        lim = tree.args.get("limit")
        sql_cap = int(str(lim.expression.this)) if isinstance(lim, exp.Limit) else self._total
        effective = min(self._total, sql_cap, max_rows)
        return [
            {"stat_date": "2026-12-26", "country_code": "US", "cost_micros": idx}
            for idx in range(effective)
        ]


async def test_executor_limit_plus_one_probe_truncation_and_small_limit_preservation() -> None:
    executor = SafeQueryExecutor()
    ctx = _make_ctx()

    # 1. Unbounded SQL matching 150 rows with max_rows=100 -> rewritten to LIMIT 101,
    #    probe row dropped, returns 100 rows with is_truncated=True and lazy 40-row preview.
    adapter_over = _RecordingAdapter(total_matched_rows=150)
    res_over = await executor.execute(
        "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26'",
        ctx,
        adapter_over,
        max_rows=100,
    )
    assert res_over.status == "ok"
    assert res_over.row_count == 100
    assert len(res_over.rows) == 100
    assert len(res_over.display_rows) == 40
    assert res_over.is_truncated is True
    assert adapter_over.last_fetch_max_rows == 101
    assert adapter_over.last_sql is not None and "LIMIT 101" in adapter_over.last_sql
    assert adapter_over.last_cost_sql is not None and "LIMIT 101" not in adapter_over.last_cost_sql

    # 2. Unbounded SQL matching exactly 100 rows with max_rows=100 -> NOT truncated!
    adapter_exact = _RecordingAdapter(total_matched_rows=100)
    res_exact = await executor.execute(
        "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26'",
        ctx,
        adapter_exact,
        max_rows=100,
    )
    assert res_exact.status == "ok"
    assert res_exact.row_count == 100
    assert res_exact.is_truncated is False

    # 3. Explicit smaller LIMIT 20 matching 150 rows -> preserved verbatim, is_truncated=False.
    adapter_topn = _RecordingAdapter(total_matched_rows=150)
    res_topn = await executor.execute(
        "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' LIMIT 20",
        ctx,
        adapter_topn,
        max_rows=100,
    )
    assert res_topn.status == "ok"
    assert res_topn.row_count == 20
    assert res_topn.is_truncated is False
    assert adapter_topn.last_fetch_max_rows == 100
    assert adapter_topn.last_sql is not None and "LIMIT 20" in adapter_topn.last_sql
    assert adapter_topn.last_cost_sql is not None and "LIMIT 20" in adapter_topn.last_cost_sql

    # 3b. Ungrouped pure aggregate skips synthetic LIMIT+1 in both EXPLAIN and fetch_rows
    # (prevents MySQL 8.2 LIMIT optimizer heuristic from flipping ALL -> slower range scan).
    adapter_agg = _RecordingAdapter(total_matched_rows=1)
    res_agg = await executor.execute(
        "SELECT SUM(cost_micros) AS total_cost FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26'",
        ctx,
        adapter_agg,
        max_rows=100,
    )
    assert res_agg.status == "ok"
    assert res_agg.is_truncated is False
    assert adapter_agg.last_cost_sql is not None and "LIMIT 101" not in adapter_agg.last_cost_sql
    assert adapter_agg.last_sql is not None and "LIMIT 101" not in adapter_agg.last_sql

    # 4. Out-of-range max_rows rejected cleanly.
    with pytest.raises(ValueError, match="max_rows"):
        await executor.execute(
            "SELECT stat_date FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
            ctx,
            adapter_topn,
            max_rows=100_001,
        )
