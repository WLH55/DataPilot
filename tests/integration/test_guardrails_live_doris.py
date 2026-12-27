"""Live Apache Doris integration tests for Gate-2.5 EXPLAIN and SafeQueryExecutor."""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pymysql
import pytest

from datapilot.data.adapters import (
    CostCheckConfig,
    DatasourceConnectionConfig,
    DorisAdapter,
)
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import GuardrailContext
from datapilot.semantic.assets import (
    ColumnAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.release import AssetRecord, build_release_package
from datapilot.semantic.retriever import AccessScope

pytestmark = pytest.mark.integration

ADS_LIVE_REF = "doris_live:tianji_bi.ads_google_ads_realtime_daily"
CTY_LIVE_REF = "doris_live:tianji_bi.country_info"


def _build_live_doris_adapter() -> DorisAdapter:
    host = os.environ.get("DATAPILOT_TEST_DORIS_HOST", "127.0.0.1")
    port = int(os.environ.get("DATAPILOT_TEST_DORIS_PORT", "19030"))
    user = os.environ.get("DATAPILOT_TEST_DORIS_USER", "root")
    password = os.environ.get("DATAPILOT_TEST_DORIS_PASSWORD", "")
    database = os.environ.get("DATAPILOT_TEST_DORIS_DB", "tianji_bi")
    try:
        conn = pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            connect_timeout=3,
            read_timeout=5,
        )
        conn.close()
    except pymysql.MySQLError as exc:
        pytest.skip(f"Local Doris not reachable at {host}:{port}/{database}: {exc}")

    return DorisAdapter(
        DatasourceConnectionConfig(
            engine="doris",
            host=host,
            port=port,
            database_name=database,
            username=user,
            password=password,
        )
    )


def _build_live_context(*, rls_bypass: bool = True) -> GuardrailContext:
    domain = DomainAsset(
        code="realtime_live",
        name="实时投放看板",
        table_refs=[ADS_LIVE_REF, CTY_LIVE_REF],
    )
    ads_tbl = TableAsset(
        datasource="doris_live",
        table_fqn="tianji_bi.ads_google_ads_realtime_daily",
        name="Google实时广告消耗日表",
        category="business",
        partition_column="stat_date",
        timezone="Asia/Shanghai",
        lookback_days=7,
    )
    cty_tbl = TableAsset(
        datasource="doris_live",
        table_fqn="tianji_bi.country_info",
        name="国家字典表",
        category="dictionary",
    )
    cols = [
        ColumnAsset(table_ref=ADS_LIVE_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(
            table_ref=ADS_LIVE_REF,
            column_name="country_code",
            name="国家编码",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=ADS_LIVE_REF, column_name="cost_micros", name="微美元消耗"),
        ColumnAsset(table_ref=ADS_LIVE_REF, column_name="clicks", name="点击数", unit="count"),
        ColumnAsset(table_ref=CTY_LIVE_REF, column_name="country_code", name="国家编码"),
        ColumnAsset(table_ref=CTY_LIVE_REF, column_name="country_name", name="国家名称"),
    ]
    joins = [
        JoinAsset(
            left_table_ref=ADS_LIVE_REF,
            right_table_ref=CTY_LIVE_REF,
            on=[JoinCondition(left_column="country_code", right_column="country_code")],
            cardinality="many_to_one",
            note="消耗表关联国家字典",
        )
    ]
    metrics = [
        SingleMetricAsset(
            domain_code="realtime_live",
            code="ad_spend",
            name="广告消耗",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=ADS_LIVE_REF, expression="SUM(cost_micros)/1000000.0")],
        )
    ]
    anchors = [
        ValueAnchorAsset(
            table_ref=ADS_LIVE_REF,
            column_name="country_code",
            raw_value="US",
            label="美国",
            synonyms=["美区"],
        )
    ]
    pkg = build_release_package(
        "realtime_live",
        [
            AssetRecord(domain),
            AssetRecord(ads_tbl),
            AssetRecord(cty_tbl),
            *(AssetRecord(c) for c in cols),
            *(AssetRecord(j) for j in joins),
            *(AssetRecord(m) for m in metrics),
            *(AssetRecord(a) for a in anchors),
        ],
    )
    return GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(
            rls_filters={"country": ("US",)} if not rls_bypass else {},
            rls_bypass=rls_bypass,
        ),
        watermarks={ADS_LIVE_REF: "2026-12-17"},
        reference_now=datetime(2026, 12, 27, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )


async def test_live_doris_explain_cost_check_and_safe_executor() -> None:
    adapter = _build_live_doris_adapter()

    # 1. Direct Doris EXPLAIN check: normal query passes, unconditional CROSS JOIN blocked
    ok_cost = await adapter.check_cost(
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_google_ads_realtime_daily "
        "WHERE stat_date = '2026-12-17' LIMIT 5",
        config=CostCheckConfig(max_partitions=366),
    )
    assert ok_cost.passed is True
    assert ok_cost.max_hit_partitions is not None and ok_cost.max_hit_partitions >= 1

    bad_cross = await adapter.check_cost(
        "SELECT a.stat_date, c.country_code "
        "FROM tianji_bi.ads_google_ads_realtime_daily a "
        "CROSS JOIN tianji_bi.country_info c LIMIT 5",
        config=CostCheckConfig(max_partitions=366),
        single_row_cross_join_safe=False,
    )
    assert bad_cross.passed is False
    assert bad_cross.reason is not None and "CROSS JOIN" in bad_cross.reason

    # 2. Full SafeQueryExecutor pipeline with RLS subquery wrapping + Chinese translation
    executor = SafeQueryExecutor()
    ctx = _build_live_context(rls_bypass=False)
    sql = (
        "SELECT a.stat_date, a.country_code, SUM(a.cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_google_ads_realtime_daily a "
        "WHERE a.stat_date >= '2026-12-01' AND a.stat_date <= '2026-12-17' "
        "GROUP BY a.stat_date, a.country_code ORDER BY a.stat_date DESC LIMIT 5"
    )
    res = await executor.execute(sql, ctx, adapter, max_rows=5)
    assert res.status == "ok", res.error_message
    assert res.rewritten_sql is not None
    assert "`country_code` = 'US'" in res.rewritten_sql
    assert res.lane == "green"
    col_names = [c.display_name for c in res.columns]
    assert col_names == ["统计日期", "国家编码", "广告消耗 (USD)"]
    for row in res.rows:
        assert row["country_code"] == "US"
    for disp in res.display_rows:
        assert disp["country_code"] == "美国"
        assert disp["ad_spend"] is None or disp["ad_spend"].startswith("$")
