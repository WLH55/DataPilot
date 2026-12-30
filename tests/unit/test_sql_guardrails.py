"""Offline unit and red-team regression tests for Gate-2 SQL AST guardrails and Gate-2.5 EXPLAIN."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pymysql
import pytest

from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    PhysicalTableSchema,
    WarehouseAdapter,
    evaluate_doris_explain_plan,
    evaluate_mysql_explain_json,
)
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import (
    GuardrailContext,
    SqlGuardrail,
)
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.bm25 import MatchedValueAnchor
from datapilot.semantic.release import AssetRecord, ReleasePackage, build_release_package
from datapilot.semantic.retriever import (
    AccessScope,
    BlockedAssetNotice,
    RetrievalResult,
    TableDetailView,
    TableExpandResult,
    VisibilityWhitelist,
)

ADS_DAILY_REF = "doris_main:tianji_bi.ads_daily"
ADS_HOURLY_REF = "doris_main:tianji_bi.ads_hourly"
COUNTRY_REF = "doris_main:tianji_bi.country_info"
GA4_REF = "doris_main:tianji_bi.ga4_users"
ROI_CFG_REF = "doris_main:tianji_bi.config_project_target_roi"
MAP_REF = "doris_main:tianji_bi.account_optimizer_map"
VIEW_REF = "doris_main:tianji_bi.v_ads_all"

FIXED_NOW = datetime(2026, 12, 27, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _build_test_package() -> ReleasePackage:
    domain = DomainAsset(
        code="realtime",
        name="实时投放看板",
        table_refs=[
            ADS_DAILY_REF,
            ADS_HOURLY_REF,
            COUNTRY_REF,
            GA4_REF,
            ROI_CFG_REF,
            MAP_REF,
            VIEW_REF,
        ],
    )
    tables = [
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_daily",
            name="广告实时日表",
            category="business",
            partition_column="stat_date",
            timezone="Asia/Shanghai",
            lookback_days=7,
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_hourly",
            name="广告实时小时表",
            category="business",
            partition_column="stat_date",
            timezone="Asia/Shanghai",
            lookback_days=3,
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.country_info",
            name="国家字典表",
            category="dictionary",
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ga4_users",
            name="GA4新用户日表",
            category="business",
            partition_column="stat_date",
            timezone="Asia/Shanghai",
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.config_project_target_roi",
            name="项目目标ROI配置表",
            category="dictionary",
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.account_optimizer_map",
            name="账户投手多对多映射表",
            category="dictionary",
        ),
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.v_ads_all",
            name="冷热合并广告视图",
            category="business",
            partition_column="stat_date",
            timezone="Asia/Shanghai",
            view_sql=(
                "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily_hist "
                "UNION ALL "
                "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily_today"
            ),
        ),
    ]
    columns = [
        # ads_daily
        ColumnAsset(table_ref=ADS_DAILY_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="country_code",
            name="国家",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=ADS_DAILY_REF, column_name="project_id", name="项目ID"),
        ColumnAsset(table_ref=ADS_DAILY_REF, column_name="account_id", name="账户ID"),
        ColumnAsset(table_ref=ADS_DAILY_REF, column_name="asset_type", name="素材类型"),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="cost_micros",
            name="微美元消耗",
            additivity="additive",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="clicks",
            name="点击数",
            additivity="additive",
            unit="count",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="roas",
            name="广告ROAS",
            additivity="non_additive",
            unit="ratio_0_1",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="dau",
            name="日活跃用户",
            additivity="semi_additive",
            unit="count",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="phone_plain",
            name="原始手机号",
            privacy="pii",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="secret_margin",
            name="机密毛利",
            privacy="confidential",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="contact_phone",
            name="联系手机",
            privacy="masked",
        ),
        ColumnAsset(
            table_ref=ADS_DAILY_REF,
            column_name="contact_email",
            name="联系邮箱",
            privacy="masked",
        ),
        # ads_hourly
        ColumnAsset(table_ref=ADS_HOURLY_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(table_ref=ADS_HOURLY_REF, column_name="stat_hour", name="小时"),
        ColumnAsset(
            table_ref=ADS_HOURLY_REF,
            column_name="country_code",
            name="国家",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=ADS_HOURLY_REF, column_name="cost_micros", name="微美元消耗"),
        # country_info
        ColumnAsset(table_ref=COUNTRY_REF, column_name="country_code", name="国家编码"),
        ColumnAsset(table_ref=COUNTRY_REF, column_name="country_name", name="国家名称"),
        # ga4_users (unregistered join with ads_daily!)
        ColumnAsset(table_ref=GA4_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(
            table_ref=GA4_REF,
            column_name="country_code",
            name="国家",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=GA4_REF, column_name="new_users", name="新用户数", unit="count"),
        # config_project_target_roi
        ColumnAsset(table_ref=ROI_CFG_REF, column_name="project_id", name="项目ID"),
        ColumnAsset(table_ref=ROI_CFG_REF, column_name="effective_start_date", name="生效开始日"),
        ColumnAsset(table_ref=ROI_CFG_REF, column_name="effective_end_date", name="生效结束日"),
        ColumnAsset(table_ref=ROI_CFG_REF, column_name="target_roi", name="目标ROI"),
        # account_optimizer_map
        ColumnAsset(table_ref=MAP_REF, column_name="account_id", name="账户ID"),
        ColumnAsset(table_ref=MAP_REF, column_name="optimizer_name", name="投手名称"),
        # v_ads_all logical view
        ColumnAsset(table_ref=VIEW_REF, column_name="stat_date", name="统计日期"),
        ColumnAsset(
            table_ref=VIEW_REF,
            column_name="country_code",
            name="国家",
            rls_dimension="country",
        ),
        ColumnAsset(table_ref=VIEW_REF, column_name="cost_micros", name="微美元消耗"),
    ]
    joins = [
        JoinAsset(
            left_table_ref=ADS_DAILY_REF,
            right_table_ref=COUNTRY_REF,
            on=[JoinCondition(left_column="country_code", right_column="country_code")],
            cardinality="many_to_one",
            note="消耗日表关联国家字典",
        ),
        JoinAsset(
            left_table_ref=ADS_DAILY_REF,
            right_table_ref=ROI_CFG_REF,
            on=[JoinCondition(left_column="project_id", right_column="project_id")],
            extra_condition=(
                "l.stat_date >= r.effective_start_date AND l.stat_date <= r.effective_end_date"
            ),
            cardinality="many_to_one",
            note="按项目和生效日期区间匹配目标ROI",
        ),
        JoinAsset(
            left_table_ref=ADS_DAILY_REF,
            right_table_ref=MAP_REF,
            on=[JoinCondition(left_column="account_id", right_column="account_id")],
            cardinality="many_to_many",
            note="广告账户与投手多对多映射",
        ),
    ]
    metrics = [
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告消耗",
            unit="USD",
            additivity="additive",
            routes=[
                MetricRoute(table_ref=ADS_DAILY_REF, expression="SUM(cost_micros)/1000000.0"),
                MetricRoute(table_ref=ADS_HOURLY_REF, expression="SUM(cost_micros)/1000000.0"),
            ],
        ),
        SingleMetricAsset(
            domain_code="realtime",
            code="ctr",
            name="点击率",
            unit="ratio_0_1",
            additivity="non_additive",
            routes=[MetricRoute(table_ref=ADS_DAILY_REF, expression="SUM(clicks)/COUNT(*)")],
        ),
    ]
    anchors = [
        ValueAnchorAsset(
            table_ref=ADS_DAILY_REF,
            column_name="asset_type",
            raw_value="2",
            label="视频",
            synonyms=["video"],
        ),
        ValueAnchorAsset(
            table_ref=ADS_DAILY_REF,
            column_name="country_code",
            raw_value="US",
            label="美国",
            synonyms=["美区"],
        ),
    ]
    records = [
        AssetRecord(domain),
        *(AssetRecord(t) for t in tables),
        *(AssetRecord(c) for c in columns),
        *(AssetRecord(j) for j in joins),
        *(AssetRecord(m) for m in metrics),
        *(AssetRecord(a) for a in anchors),
    ]
    return build_release_package("realtime", records)


def _make_context(
    *,
    rls_filters: Mapping[str, tuple[str, ...]] | None = None,
    rls_bypass: bool = False,
    can_view_masked: bool = True,
    can_view_confidential: bool = False,
    visible_table_refs: Sequence[str] | None = None,
    blocked_assets: Sequence[BlockedAssetNotice] = (),
) -> GuardrailContext:
    pkg = _build_test_package()
    scope = AccessScope(
        can_view_masked=can_view_masked,
        can_view_confidential=can_view_confidential,
        rls_filters={"country": ("US", "CA")} if rls_filters is None else rls_filters,
        rls_bypass=rls_bypass,
    )
    return GuardrailContext.from_release_package(
        pkg,
        access_scope=scope,
        visible_table_refs=visible_table_refs,
        watermarks={ADS_DAILY_REF: "2026-12-26", GA4_REF: "2026-12-26"},
        blocked_assets=blocked_assets,
        reference_now=FIXED_NOW,
    )


def test_access_scope_backward_compatible_and_context_incremental_merge() -> None:
    legacy_scope = AccessScope(allowed_table_refs=frozenset({ADS_DAILY_REF, COUNTRY_REF}))
    assert legacy_scope.rls_filters == {}
    assert legacy_scope.rls_bypass is False
    assert legacy_scope.rls_values_for("country") is None

    pkg = _build_test_package()
    ads_tbl = next(t for t in pkg.tables if t.table_ref == ADS_DAILY_REF)
    ads_cols = tuple(
        c for c in pkg.columns if c.table_ref == ADS_DAILY_REF and legacy_scope.allows_column(c)
    )
    cty_tbl = next(t for t in pkg.tables if t.table_ref == COUNTRY_REF)
    cty_cols = tuple(c for c in pkg.columns if c.table_ref == COUNTRY_REF)

    retrieval = RetrievalResult(
        status="ok",
        retrieval_mode="bm25_only",
        domain=pkg.domain,
        tables=(TableDetailView(table=ads_tbl, columns=ads_cols, watermark_date="2026-12-26"),),
        metrics=tuple(pkg.metrics),
        value_anchors=(
            MatchedValueAnchor(
                table_ref=ADS_DAILY_REF,
                column_name="country_code",
                raw_value="US",
                label="美国",
                matched_term="美区",
            ),
        ),
        visibility_whitelist=VisibilityWhitelist(allowed_tables=(ADS_DAILY_REF,)),
    )
    scope = AccessScope(rls_filters={"country": ("US",)})
    ctx = GuardrailContext.from_retrieval(retrieval, access_scope=scope, reference_now=FIXED_NOW)
    assert ADS_DAILY_REF in ctx.tables
    assert COUNTRY_REF not in ctx.tables

    expanded = TableExpandResult(
        domain_code="realtime",
        release_version=1,
        table_view=TableDetailView(table=cty_tbl, columns=cty_cols),
        value_anchors=(),
        rules=(),
        direct_joins=(pkg.joins[0],),
        blocked_assets=(),
        visibility_whitelist=VisibilityWhitelist(allowed_tables=(COUNTRY_REF,)),
    )
    merged = ctx.merge_expand(expanded)
    assert ADS_DAILY_REF in merged.tables
    assert COUNTRY_REF in merged.tables
    assert len(merged.joins) == 1


@pytest.mark.parametrize(
    ("sql", "expected_code"),
    [
        ("", "empty_sql"),
        (
            "DELETE FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
            "non_readonly_statement",
        ),
        (
            "SELECT stat_date FROM tianji_bi.ads_daily "
            "WHERE stat_date = '2026-12-26'; DROP TABLE x",
            "multiple_statements_forbidden",
        ),
        (
            "SELECT /*!50000 1 */ stat_date FROM tianji_bi.ads_daily "
            "WHERE stat_date = '2026-12-26'",
            "executable_comment_or_hint_forbidden",
        ),
        (
            "SELECT /*+ SET_VAR(query_timeout=999) */ stat_date FROM tianji_bi.ads_daily "
            "WHERE stat_date = '2026-12-26'",
            "executable_comment_or_hint_forbidden",
        ),
        (
            "SELECT SLEEP(5) AS x FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
            "dangerous_function_forbidden",
        ),
        (
            "SELECT stat_date FROM mysql_catalog.tianji_bi.ads_daily "
            "WHERE stat_date = '2026-12-26'",
            "external_catalog_forbidden",
        ),
        (
            "SELECT * FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
            "select_star_forbidden",
        ),
        (
            "SELECT a.* FROM tianji_bi.ads_daily a WHERE a.stat_date = '2026-12-26'",
            "select_star_forbidden",
        ),
    ],
)
def test_gate_2_1_readonly_and_star_blocking(sql: str, expected_code: str) -> None:
    guard = SqlGuardrail()
    decision = guard.validate_and_rewrite(sql, _make_context(), dialect="doris")
    assert decision.passed is False
    assert any(v.code == expected_code for v in decision.violations)


def test_gate_2_1_allows_count_star() -> None:
    guard = SqlGuardrail()
    sql = "SELECT COUNT(*) AS row_cnt FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    decision = guard.validate_and_rewrite(sql, _make_context(), dialect="doris")
    assert decision.passed is True
    assert decision.rewritten_sql is not None


def test_gate_2_2_view_drift_and_pii_side_channel_blocking() -> None:
    guard = SqlGuardrail()

    # Not-in-View table
    ctx_small = _make_context(visible_table_refs=[ADS_DAILY_REF])
    res = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info", ctx_small, dialect="doris"
    )
    assert not res.passed
    assert res.violations[0].code == "table_not_in_view"

    # Drifted blocked column
    drift_notice = BlockedAssetNotice(
        asset_type=AssetType.COLUMN,
        asset_key=f"{ADS_DAILY_REF}|clicks",
        table_ref=ADS_DAILY_REF,
        column_name="clicks",
        drift_kind="column_dropped",
        detail="列 clicks 已被删除",
    )
    ctx_drift = _make_context(blocked_assets=(drift_notice,))
    res_drift = guard.validate_and_rewrite(
        "SELECT clicks FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        ctx_drift,
        dialect="doris",
    )
    assert not res_drift.passed
    assert res_drift.violations[0].code == "column_drift_blocked"

    # PII side-channel in WHERE / GROUP BY / ORDER BY / correlated subquery
    ctx = _make_context()
    for bad_sql in (
        "SELECT stat_date FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' AND phone_plain LIKE '138%'",
        "SELECT stat_date FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' GROUP BY stat_date, phone_plain",
        "SELECT stat_date FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' ORDER BY phone_plain",
        "SELECT a.stat_date FROM tianji_bi.ads_daily a WHERE a.stat_date = '2026-12-26' "
        "AND EXISTS (SELECT 1 FROM tianji_bi.country_info c WHERE c.country_code = a.phone_plain)",
    ):
        pii_res = guard.validate_and_rewrite(bad_sql, ctx, dialect="doris")
        assert not pii_res.passed
        assert pii_res.violations[0].code == "pii_column_forbidden"

    # Confidential column blocked unless authorized
    conf_sql = "SELECT secret_margin FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
    assert not guard.validate_and_rewrite(conf_sql, ctx, dialect="doris").passed
    assert guard.validate_and_rewrite(
        conf_sql, _make_context(can_view_confidential=True), dialect="doris"
    ).passed


def test_gate_2_2_rls_fail_closed_and_subquery_wrapping_against_bypasses() -> None:
    guard = SqlGuardrail()
    sql_simple = (
        "SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' GROUP BY stat_date"
    )

    # Missing or empty RLS -> strict Fail-Closed
    for bad_rls in ({}, {"country": ()}):
        blocked = guard.validate_and_rewrite(
            sql_simple, _make_context(rls_filters=bad_rls), dialect="doris"
        )
        assert not blocked.passed
        assert blocked.violations[0].code == "rls_missing_permission"

    # Explicit rls_bypass allows query without RLS WHERE
    bypass = guard.validate_and_rewrite(
        sql_simple, _make_context(rls_filters={}, rls_bypass=True), dialect="doris"
    )
    assert bypass.passed
    assert bypass.rewritten_sql is not None
    assert "phone_plain" not in bypass.rewritten_sql

    # Red-team RLS bypass attempts: OR 1=1, CTE, UNION ALL, LEFT JOIN
    ctx = _make_context(rls_filters={"country": ("US", "CA")})
    sql_or = (
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26' AND (country_code = 'JP' OR 1 = 1)"
    )
    res_or = guard.validate_and_rewrite(sql_or, ctx, dialect="doris")
    assert res_or.passed and res_or.rewritten_sql is not None
    assert "`country_code` IN ('US', 'CA')" in res_or.rewritten_sql
    assert "phone_plain" not in res_or.rewritten_sql

    sql_cte_union = (
        "WITH base AS (SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26') "
        "SELECT stat_date, country_code, cost_micros FROM base "
        "UNION ALL "
        "SELECT stat_date, country_code, cost_micros FROM tianji_bi.ads_hourly "
        "WHERE stat_date = '2026-12-26'"
    )
    res_union = guard.validate_and_rewrite(sql_cte_union, ctx, dialect="doris")
    assert res_union.passed and res_union.rewritten_sql is not None
    # Both physical tables independently wrapped with RLS
    assert res_union.rewritten_sql.count("`country_code` IN ('US', 'CA')") == 2

    # Logical view_sql expansion with RLS wrapping
    sql_view = (
        "SELECT stat_date, SUM(cost_micros) AS total_micros FROM tianji_bi.v_ads_all "
        "WHERE stat_date = '2026-12-26' GROUP BY stat_date"
    )
    res_view = guard.validate_and_rewrite(sql_view, ctx, dialect="doris")
    assert res_view.passed and res_view.rewritten_sql is not None
    assert "ads_daily_hist" in res_view.rewritten_sql
    assert "ads_daily_today" in res_view.rewritten_sql
    assert "`country_code` IN ('US', 'CA')" in res_view.rewritten_sql


def test_gate_2_3_partition_pruning_and_366_day_span() -> None:
    guard = SqlGuardrail()
    ctx = _make_context()

    # Blocked cases
    bad_cases = [
        ("SELECT cost_micros FROM tianji_bi.ads_daily", "partition_filter_missing"),
        (
            "SELECT cost_micros FROM tianji_bi.ads_daily "
            "WHERE DATE_FORMAT(stat_date, '%Y-%m') = '2026-12'",
            "partition_column_wrapped_in_function",
        ),
        (
            "SELECT cost_micros FROM tianji_bi.ads_daily "
            "WHERE stat_date = '2026-12-26' OR country_code = 'US'",
            "partition_filter_in_or",
        ),
        (
            "SELECT cost_micros FROM tianji_bi.ads_daily WHERE stat_date <= '2026-12-26'",
            "partition_missing_lower_bound",
        ),
        (
            "SELECT cost_micros FROM tianji_bi.ads_daily WHERE stat_date >= '2025-01-01'",
            "partition_span_exceeded",
        ),
        (
            "SELECT cost_micros FROM tianji_bi.ads_daily "
            "WHERE stat_date BETWEEN '2025-01-01' AND '2026-12-26'",
            "partition_span_exceeded",
        ),
    ]
    for bad_sql, expected in bad_cases:
        res = guard.validate_and_rewrite(bad_sql, ctx, dialect="doris")
        assert not res.passed, bad_sql
        assert res.violations[0].code == expected, (bad_sql, res.violations)

    # Allowed cases: exact year (<=366), lower-only within span, relative date, unpartitioned dict
    ok_cases = [
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date >= '2026-01-01' AND stat_date <= '2026-12-27'",
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_daily WHERE stat_date >= '2026-12-01'",
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 7 DAY)",
        "SELECT stat_date, cost_micros FROM tianji_bi.ads_daily "
        "WHERE stat_date IN ('2026-12-25', '2026-12-26')",
        "SELECT country_code, country_name FROM tianji_bi.country_info",
    ]
    for ok_sql in ok_cases:
        res = guard.validate_and_rewrite(ok_sql, ctx, dialect="doris")
        assert res.passed, (ok_sql, res.violations)


def test_gate_2_4_additivity_routes_joins_and_yellow_preaggregation() -> None:
    guard = SqlGuardrail()
    ctx = _make_context()

    # Non-additive AVG / SUM blocked
    res_avg = guard.validate_and_rewrite(
        "SELECT AVG(roas) AS avg_roas FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_avg.passed
    assert res_avg.violations[0].code == "non_additive_aggregation_forbidden"

    # Semi-additive SUM across multiple days blocked unless grouped by stat_date or single day
    res_semi_bad = guard.validate_and_rewrite(
        "SELECT SUM(dau) AS total_dau FROM tianji_bi.ads_daily "
        "WHERE stat_date BETWEEN '2026-12-20' AND '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_semi_bad.passed
    assert res_semi_bad.violations[0].code == "semi_additive_sum_across_time"

    res_semi_single = guard.validate_and_rewrite(
        "SELECT SUM(dau) AS day_dau FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert res_semi_single.passed

    res_semi_grouped = guard.validate_and_rewrite(
        "SELECT stat_date, SUM(dau) AS day_dau FROM tianji_bi.ads_daily "
        "WHERE stat_date BETWEEN '2026-12-20' AND '2026-12-26' GROUP BY stat_date",
        ctx,
        dialect="doris",
    )
    assert res_semi_grouped.passed

    # Single-metric routes[] enforcement
    res_wrong_route = guard.validate_and_rewrite(
        "SELECT SUM(new_users) AS ad_spend FROM tianji_bi.ga4_users WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_wrong_route.passed
    assert res_wrong_route.violations[0].code == "metric_route_mismatch"

    # Registered safe many_to_one join -> GREEN
    res_green_join = guard.validate_and_rewrite(
        "SELECT c.country_name, SUM(a.cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.country_info c ON a.country_code = c.country_code "
        "WHERE a.stat_date = '2026-12-26' GROUP BY c.country_name",
        ctx,
        dialect="doris",
    )
    assert res_green_join.passed and res_green_join.lane == "green"

    # Registered join with extra_condition: missing extra -> blocked; with extra -> green
    res_missing_extra = guard.validate_and_rewrite(
        "SELECT a.project_id, r.target_roi FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.config_project_target_roi r ON a.project_id = r.project_id "
        "WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_missing_extra.passed
    assert res_missing_extra.violations[0].code == "join_missing_extra_condition"

    res_with_extra = guard.validate_and_rewrite(
        "SELECT a.project_id, r.target_roi FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.config_project_target_roi r "
        "ON a.project_id = r.project_id "
        "AND a.stat_date >= r.effective_start_date AND a.stat_date <= r.effective_end_date "
        "WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert res_with_extra.passed and res_with_extra.lane == "green"

    # Many-to-many without pre-agg -> blocked
    res_m2m = guard.validate_and_rewrite(
        "SELECT a.account_id, m.optimizer_name FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.account_optimizer_map m ON a.account_id = m.account_id "
        "WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_m2m.passed
    assert res_m2m.violations[0].code == "join_fanout_risk"

    # Unregistered join (ads_daily <-> ga4_users): bare join blocked
    res_unreg_bare = guard.validate_and_rewrite(
        "SELECT a.country_code, SUM(a.cost_micros) AS c, SUM(g.new_users) AS u "
        "FROM tianji_bi.ads_daily a "
        "JOIN tianji_bi.ga4_users g "
        "ON a.stat_date = g.stat_date AND a.country_code = g.country_code "
        "WHERE a.stat_date = '2026-12-26' AND g.stat_date = '2026-12-26' "
        "GROUP BY a.country_code",
        ctx,
        dialect="doris",
    )
    assert not res_unreg_bare.passed
    assert res_unreg_bare.violations[0].code == "unregistered_join_requires_preagg"

    # Unregistered join with BOTH sides pre-aggregated to 1:1 -> YELLOW allowed!
    res_unreg_yellow = guard.validate_and_rewrite(
        "WITH spend_by_c AS ("
        "  SELECT country_code, SUM(cost_micros)/1000000.0 AS spend "
        "  FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' GROUP BY country_code"
        "), users_by_c AS ("
        "  SELECT country_code, SUM(new_users) AS new_u "
        "  FROM tianji_bi.ga4_users WHERE stat_date = '2026-12-26' GROUP BY country_code"
        ") "
        "SELECT s.country_code, s.spend, u.new_u "
        "FROM spend_by_c s LEFT JOIN users_by_c u ON s.country_code = u.country_code",
        ctx,
        dialect="doris",
    )
    assert res_unreg_yellow.passed
    assert res_unreg_yellow.lane == "yellow"
    assert any("未登记探索连表" in r for r in res_unreg_yellow.yellow_reasons)

    # Multi-row CROSS JOIN blocked vs single-row share CROSS JOIN allowed
    res_bad_cross = guard.validate_and_rewrite(
        "SELECT a.stat_date, c.country_code FROM tianji_bi.ads_daily a "
        "CROSS JOIN tianji_bi.country_info c WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not res_bad_cross.passed
    assert res_bad_cross.violations[0].code == "cartesian_join_forbidden"

    res_share_cross = guard.validate_and_rewrite(
        "WITH by_c AS ("
        "  SELECT country_code, SUM(cost_micros) AS spend "
        "  FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' GROUP BY country_code"
        "), grand_total AS ("
        "  SELECT SUM(cost_micros) AS total_spend "
        "  FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
        ") "
        "SELECT b.country_code, b.spend / t.total_spend AS share "
        "FROM by_c b CROSS JOIN grand_total t",
        ctx,
        dialect="doris",
    )
    assert res_share_cross.passed
    assert res_share_cross.single_row_cross_join_safe is True


def test_gate_2_5_doris_and_mysql_explain_evaluators() -> None:
    cfg = CostCheckConfig(max_partitions=366, max_mysql_full_scan_rows=100_000)

    # Doris: ok partitions
    doris_ok = """
    0:VOlapScanNode(183)
       TABLE: tianji_bi.ads_daily(ads_daily)
       partitions=7/365 (ads_daily)
       cardinality=12000
    """
    r1 = evaluate_doris_explain_plan(doris_ok, config=cfg)
    assert r1.passed and r1.max_hit_partitions == 7

    # Doris: partition explosion
    doris_too_many = """
    0:VOlapScanNode(183)
       partitions=500/730 (ads_daily)
       cardinality=5000000
    """
    r2 = evaluate_doris_explain_plan(doris_too_many, config=cfg)
    assert not r2.passed and r2.max_hit_partitions == 500

    # Doris: multi-row unconditional NESTED LOOP JOIN blocked vs single-row share allowed
    doris_cross = """
    3:VNESTED LOOP JOIN(474)
    |  join op: CROSS JOIN()
    |  cardinality=100000
    2:VOlapScanNode(433)
       partitions=1/1 (ads_daily)
    """
    assert not evaluate_doris_explain_plan(
        doris_cross, config=cfg, single_row_cross_join_safe=False
    ).passed
    assert evaluate_doris_explain_plan(
        doris_cross, config=cfg, single_row_cross_join_safe=True
    ).passed

    # MySQL: big table full scan blocked vs small dictionary table ALL allowed
    mysql_big_all = {
        "query_block": {
            "table": {
                "table_name": "ads_daily",
                "access_type": "ALL",
                "rows_examined_per_scan": 500_000,
            }
        }
    }
    r_my_bad = evaluate_mysql_explain_json(mysql_big_all, config=cfg)
    assert not r_my_bad.passed and r_my_bad.scanned_rows_estimate == 500_000

    mysql_small_dict = {
        "query_block": {
            "nested_loop": [
                {
                    "table": {
                        "table_name": "country_info",
                        "access_type": "ALL",
                        "rows_examined_per_scan": 200,
                    }
                },
                {
                    "table": {
                        "table_name": "ads_daily",
                        "access_type": "range",
                        "rows_examined_per_scan": 8000,
                    }
                },
            ]
        }
    }
    r_my_ok = evaluate_mysql_explain_json(mysql_small_dict, config=cfg)
    assert r_my_ok.passed and r_my_ok.scanned_rows_estimate == 8000


class _ExecutorStubAdapter(WarehouseAdapter):
    engine_type = "doris"

    def __init__(
        self,
        *,
        cost_result: CostCheckResult | None = None,
        rows: list[dict[str, Any]] | None = None,
        raise_on_fetch: Exception | None = None,
    ) -> None:
        super().__init__(
            DatasourceConnectionConfig(
                engine="doris",
                host="127.0.0.1",
                port=19030,
                database_name="tianji_bi",
                username="root",
                password="",
            )
        )
        self._cost_result = cost_result or CostCheckResult(passed=True, max_hit_partitions=1)
        self._rows = rows if rows is not None else []
        self._raise_on_fetch = raise_on_fetch
        self.cost_calls = 0
        self.fetch_calls = 0
        self.last_sql: str | None = None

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
        del database, safe_sql, config, single_row_cross_join_safe, safe_cross_join_count
        self.cost_calls += 1
        return self._cost_result

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        del params, max_rows, database, catalog
        self.fetch_calls += 1
        self.last_sql = sql
        if self._raise_on_fetch is not None:
            raise self._raise_on_fetch
        return list(self._rows)


async def test_safe_query_executor_short_circuits_and_signals_drift() -> None:
    executor = SafeQueryExecutor()
    ctx = _make_context()

    # 1. Blocked by AST -> zero warehouse calls
    adapter_blocked = _ExecutorStubAdapter()
    r_blocked = await executor.execute(
        "SELECT * FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        ctx,
        adapter_blocked,
    )
    assert r_blocked.status == "blocked"
    assert adapter_blocked.cost_calls == 0
    assert adapter_blocked.fetch_calls == 0

    # 2. Blocked by EXPLAIN cost -> zero fetch_rows calls
    adapter_cost = _ExecutorStubAdapter(
        cost_result=CostCheckResult(passed=False, reason="命中分区超限", max_hit_partitions=500)
    )
    valid_sql = (
        "SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' GROUP BY stat_date"
    )
    r_cost = await executor.execute(valid_sql, ctx, adapter_cost)
    assert r_cost.status == "cost_blocked"
    assert adapter_cost.cost_calls == 1
    assert adapter_cost.fetch_calls == 0

    # 3. Runtime Unknown column (1054) -> execution_error + schema_drift_suspected=True
    adapter_drift = _ExecutorStubAdapter(
        raise_on_fetch=pymysql.OperationalError(
            1054, "Unknown column 'cost_micros' in 'field list'"
        )
    )
    r_drift = await executor.execute(valid_sql, ctx, adapter_drift)
    assert r_drift.status == "execution_error"
    assert r_drift.schema_drift_suspected is True
    assert r_drift.cost_check is not None and r_drift.cost_check.passed is True
    assert ADS_DAILY_REF in r_drift.referenced_tables


def test_red_team_h1_to_h10_and_m2_to_m8_regressions() -> None:
    """Regression suite locking down every HIGH/MEDIUM/LOW red-tier review finding."""
    guard = SqlGuardrail()
    ctx = _make_context()

    # H1: UNION ORDER BY / LIMIT subqueries blocked
    for bad_union in (
        "SELECT country_code FROM tianji_bi.country_info "
        "UNION ALL SELECT country_code FROM tianji_bi.country_info "
        "ORDER BY (SELECT MAX(cost_micros) FROM tianji_bi.ads_daily)",
        "SELECT country_code FROM tianji_bi.country_info "
        "LIMIT (SELECT COUNT(*) FROM tianji_bi.country_info)",
    ):
        assert not guard.validate_and_rewrite(bad_union, ctx, dialect="doris").passed

    # H2.1: Parenthesized root query keeps column_lineages & is_masked
    paren_res = guard.validate_and_rewrite(
        "(SELECT contact_phone FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26')",
        ctx,
        dialect="doris",
    )
    assert paren_res.passed
    assert len(paren_res.column_lineages) == 1
    assert paren_res.column_lineages[0].is_masked is True

    # H2.2 + M6: Unqualified scalar subquery passes and propagates is_masked / non_additive
    scalar_res = guard.validate_and_rewrite(
        "SELECT c.country_code, "
        "(SELECT MAX(contact_phone) FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26') "
        "AS tel FROM tianji_bi.country_info c",
        ctx,
        dialect="doris",
    )
    assert scalar_res.passed, scalar_res.violations
    tel_lin = next(lin for lin in scalar_res.column_lineages if lin.output_name == "tel")
    assert tel_lin.is_masked is True

    # H2.3: Duplicate output alias on outer SELECT blocked
    dup_res = guard.validate_and_rewrite(
        "SELECT contact_phone AS x, country_code AS x "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not dup_res.passed
    assert dup_res.violations[0].code == "duplicate_output_column_name"

    # H3: Hidden confidential RLS column carried via TableDetailView.rls_columns stays Fail-Closed
    hidden_rls_col = ColumnAsset(
        table_ref=COUNTRY_REF,
        column_name="tenant_id",
        name="租户ID",
        privacy="confidential",
        rls_dimension="tenant",
    )
    pkg = _build_test_package()
    cty_tbl = next(t for t in pkg.tables if t.table_ref == COUNTRY_REF)
    cty_cols = tuple(c for c in pkg.columns if c.table_ref == COUNTRY_REF)
    ret_hidden = RetrievalResult(
        status="ok",
        retrieval_mode="bm25_only",
        domain=pkg.domain,
        tables=(
            TableDetailView(
                table=cty_tbl,
                columns=cty_cols,
                rls_columns=(hidden_rls_col,),
            ),
        ),
    )
    ctx_hidden = GuardrailContext.from_retrieval(
        ret_hidden,
        access_scope=AccessScope(can_view_confidential=False, rls_filters={}, rls_bypass=False),
        reference_now=FIXED_NOW,
    )
    r_hidden = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info", ctx_hidden, dialect="doris"
    )
    assert not r_hidden.passed
    assert r_hidden.violations[0].code == "rls_missing_permission"

    # H4: Unqualified HAVING / QUALIFY PII & AVG(roas) blocked (even with alias shadowing)
    for having_sql in (
        "SELECT country_code FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "GROUP BY country_code HAVING MAX(phone_plain) LIKE '138%'",
        "SELECT country_code FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "GROUP BY country_code HAVING AVG(roas) > 1",
        "SELECT country_code, 1 AS roas FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "GROUP BY country_code HAVING AVG(roas) > 0",
        "SELECT country_code FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "QUALIFY ROW_NUMBER() OVER (PARTITION BY phone_plain ORDER BY clicks) = 1",
    ):
        assert not guard.validate_and_rewrite(having_sql, ctx, dialect="doris").passed, having_sql

    # H5: Partition bypasses blocked (col=col, huge MINUTE interval, arbitrary non-date literal)
    for part_bypass in (
        "SELECT a.country_code FROM tianji_bi.ads_daily a "
        "INNER JOIN tianji_bi.ga4_users b ON a.stat_date = b.stat_date "
        "AND a.country_code = b.country_code",
        "SELECT country_code FROM tianji_bi.ads_daily "
        "WHERE stat_date >= CURRENT_DATE() - INTERVAL 9999999 MINUTE",
        "SELECT country_code FROM tianji_bi.ads_daily WHERE stat_date >= 0",
        "SELECT country_code FROM tianji_bi.ads_daily WHERE stat_date >= CONCAT('2020', '-01-01')",
    ):
        assert not guard.validate_and_rewrite(part_bypass, ctx, dialect="doris").passed, part_bypass

    # L1: LEFT JOIN right-table partition filter in ON allowed (when pre-agg/registered)
    left_on_res = guard.validate_and_rewrite(
        "SELECT a.country_code, r.target_roi FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.config_project_target_roi r "
        "ON a.project_id = r.project_id "
        "AND a.stat_date >= r.effective_start_date AND a.stat_date <= r.effective_end_date "
        "WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert left_on_res.passed

    # H6: Parenthesized JOIN in FROM rejected
    paren_join = guard.validate_and_rewrite(
        "SELECT a.country_code, g.new_users "
        "FROM (tianji_bi.ads_daily a CROSS JOIN tianji_bi.ga4_users g) "
        "WHERE a.stat_date = '2026-12-26' AND g.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert not paren_join.passed
    assert paren_join.violations[0].code == "parenthesized_join_forbidden"

    # H7: Windowed aggregate SUM() OVER () is NOT single-row
    win_cross = guard.validate_and_rewrite(
        "WITH a AS (SELECT country_code, SUM(cost_micros) OVER () AS w "
        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'), "
        "b AS (SELECT country_code, SUM(new_users) OVER () AS s "
        "FROM tianji_bi.ga4_users WHERE stat_date = '2026-12-26') "
        "SELECT a.country_code, a.w, b.s FROM a CROSS JOIN b",
        ctx,
        dialect="doris",
    )
    assert not win_cross.passed
    assert win_cross.violations[0].code == "cartesian_join_forbidden"

    # H8: Doris EXPLAIN top-level COUNT(*) does NOT excuse multi-row CROSS JOIN below it
    doris_top_agg_cross = """
    4:VAGGREGATION (merge finalize)
       output: count(*)
    3:VNESTED LOOP JOIN(474)
    |  join op: CROSS JOIN()
    |  cardinality=1000000
    |   |----2:VOlapScanNode(433)
       partitions=1/1 (ads_daily)
    """
    assert not evaluate_doris_explain_plan(doris_top_agg_cross).passed

    # H9: Semi-additive SUM(dau) blocked under GROUP BY DATE_FORMAT(stat_date) and multi-day UNION
    for semi_bypass in (
        "SELECT DATE_FORMAT(stat_date, '%Y-%m') AS ym, SUM(dau) AS m_dau "
        "FROM tianji_bi.ads_daily WHERE stat_date BETWEEN '2026-12-01' AND '2026-12-26' "
        "GROUP BY DATE_FORMAT(stat_date, '%Y-%m')",
        "SELECT SUM(dau) AS s FROM ("
        "  SELECT dau FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
        "  UNION ALL "
        "  SELECT dau FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-27'"
        ") t",
    ):
        r_sb = guard.validate_and_rewrite(semi_bypass, ctx, dialect="doris")
        assert not r_sb.passed and r_sb.violations[0].code == "semi_additive_sum_across_time"

    # H10: 3-part db.tbl.col strips db qualifier after RLS wrapping & rejects wrong db
    three_part = guard.validate_and_rewrite(
        "SELECT tianji_bi.ads_daily.country_code FROM tianji_bi.ads_daily "
        "WHERE tianji_bi.ads_daily.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    )
    assert three_part.passed and three_part.rewritten_sql is not None
    assert "tianji_bi.ads_daily.country_code" not in three_part.rewritten_sql
    assert not guard.validate_and_rewrite(
        "SELECT other_db.ads_daily.country_code FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    ).passed

    # M2: --' comment before /*+ hint */ caught
    assert not guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info --'\n/*+ SET_VAR(query_timeout=999) */",
        ctx,
        dialect="doris",
    ).passed

    # M3: Case-insensitive metric code routes[] enforcement
    assert not guard.validate_and_rewrite(
        "SELECT SUM(new_users) AS AD_SPEND FROM tianji_bi.ga4_users WHERE stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    ).passed

    # M4: RIGHT JOIN on many_to_one checks left_preagg (blocks unaggregated left many-side)
    r_right = guard.validate_and_rewrite(
        "SELECT b.country_code, SUM(a.cost_micros) AS c "
        "FROM tianji_bi.ads_daily a "
        "RIGHT JOIN ("
        "  SELECT country_code FROM tianji_bi.country_info GROUP BY country_code"
        ") b ON a.country_code = b.country_code "
        "WHERE a.stat_date = '2026-12-26' GROUP BY b.country_code",
        ctx,
        dialect="doris",
    )
    assert not r_right.passed
    assert r_right.violations[0].code == "join_fanout_risk"

    # M5: ROW_NUMBER() = 1 spoofed via aliased column blocked
    r_rn_spoof = guard.validate_and_rewrite(
        "WITH x AS ("
        "  SELECT cost_micros AS country_code, "
        "  ROW_NUMBER() OVER (PARTITION BY country_code ORDER BY stat_date) AS rn "
        "  FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'"
        "), y AS (SELECT country_code FROM x WHERE rn = 1), "
        "z AS (SELECT country_code FROM tianji_bi.ga4_users "
        "WHERE stat_date = '2026-12-26' GROUP BY country_code) "
        "SELECT y.country_code FROM y JOIN z ON y.country_code = z.country_code",
        ctx,
        dialect="doris",
    )
    assert not r_rn_spoof.passed

    # M7: WITH RECURSIVE & @x := 1 session variable blocked
    assert not guard.validate_and_rewrite(
        "WITH RECURSIVE r AS (SELECT country_code FROM tianji_bi.country_info "
        "UNION ALL SELECT country_code FROM r) SELECT country_code FROM r",
        ctx,
        dialect="doris",
    ).passed
    assert not guard.validate_and_rewrite(
        "SELECT @x := 1 AS v FROM tianji_bi.country_info",
        ctx,
        dialect="mysql",
    ).passed

    # M8: AccessScope merges case-colliding RLS filter keys
    merged_scope = AccessScope(rls_filters={"country": ("US",), "COUNTRY": ("CA",)})
    assert merged_scope.rls_values_for("country") == ("US", "CA")

    # L2: extra_condition requires matching predicate semantics (not negated or tautological)
    assert not guard.validate_and_rewrite(
        "SELECT a.project_id, r.target_roi FROM tianji_bi.ads_daily a "
        "LEFT JOIN tianji_bi.config_project_target_roi r "
        "ON a.project_id = r.project_id "
        "AND r.effective_start_date = r.effective_start_date "
        "AND r.effective_end_date = r.effective_end_date "
        "WHERE a.stat_date = '2026-12-26'",
        ctx,
        dialect="doris",
    ).passed


def test_gate_2_1_anti_select_null_and_top_level_limit_clamp() -> None:
    guard = SqlGuardrail()
    ctx = _make_context()

    # 1. Pure constant / SELECT NULL / zero-column FROM queries are blocked.
    for bad_sql in (
        "SELECT NULL AS total_cost",
        "SELECT 9999999 AS profit",
        "SELECT 0 AS total_cost FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' LIMIT 1",
        "SELECT 'US' AS region, 123 AS val FROM tianji_bi.country_info",
    ):
        dec = guard.validate_and_rewrite(bad_sql, ctx, dialect="mysql")
        assert not dec.passed, bad_sql
        assert dec.violations[0].code == "constant_only_query_forbidden"

    # 2. COUNT(*) and CTE COUNT(*) are allowed because they read real table rows.
    for ok_cnt_sql in (
        "SELECT COUNT(*) AS row_cnt FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
        "WITH c AS (SELECT COUNT(*) AS row_cnt FROM tianji_bi.ads_daily "
        "WHERE stat_date = '2026-12-26') SELECT row_cnt FROM c",
    ):
        dec_ok = guard.validate_and_rewrite(ok_cnt_sql, ctx, dialect="mysql")
        assert dec_ok.passed, dec_ok.violations
        assert dec_ok.column_lineages[0].is_count_agg is True

    # 3. Top-level LIMIT clamping preserves smaller LIMIT <= max_rows and clamps unbounded/large.
    dec_small = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info LIMIT 20",
        ctx,
        dialect="mysql",
        max_rows=100,
    )
    assert dec_small.passed
    assert dec_small.limit_probe_applied is False
    assert dec_small.rewritten_sql is not None and "LIMIT 20" in dec_small.rewritten_sql

    dec_unbounded = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info",
        ctx,
        dialect="mysql",
        max_rows=100,
    )
    assert dec_unbounded.passed
    assert dec_unbounded.limit_probe_applied is True
    assert dec_unbounded.rewritten_sql is not None and "LIMIT 101" in dec_unbounded.rewritten_sql

    dec_large = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info LIMIT 50000",
        ctx,
        dialect="mysql",
        max_rows=100,
    )
    assert dec_large.passed
    assert dec_large.limit_probe_applied is True
    assert dec_large.rewritten_sql is not None and "LIMIT 101" in dec_large.rewritten_sql

    dec_union = guard.validate_and_rewrite(
        "SELECT country_code FROM tianji_bi.country_info "
        "UNION ALL SELECT country_code FROM tianji_bi.country_info",
        ctx,
        dialect="mysql",
        max_rows=100,
    )
    assert dec_union.passed
    assert dec_union.limit_probe_applied is True
    assert dec_union.rewritten_sql is not None and "LIMIT 101" in dec_union.rewritten_sql
