"""Pure offline unit tests for JOIN probes, smoke preview builders, and drift tracing."""

from __future__ import annotations

import pytest

from datapilot.data.adapters.base import PhysicalColumnInfo
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
)
from datapilot.semantic.linter import parse_safe_expression
from datapilot.semantic.probes import (
    DuplicateKeySample,
    PhysicalColumnDrift,
    analyze_extra_condition,
    build_duplicate_key_samples_sql,
    build_key_uniqueness_sql,
    build_left_join_fanout_sql,
    build_metric_route_smoke_sql,
    build_partitioned_key_uniqueness_sql,
    detect_missing_release_columns,
    detect_table_drifts,
    evaluate_left_join_fanout_probe,
    evaluate_uniqueness_join_probe,
    extract_baseline_type_from_detail,
    extract_query_columns_for_table,
    find_drifted_release_assets,
    is_schema_drift_db_error,
    is_type_change_breaking,
    select_changed_metrics,
    select_changed_routes,
)
from datapilot.semantic.release import AssetRecord, build_release_package


def _sample_tables() -> tuple[TableAsset, TableAsset]:
    ads = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
        default_filter="is_deleted = 0",
    )
    cfg = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.config_roi",
        name="目标ROI配置表",
        category="dictionary",
    )
    return ads, cfg


def test_join_probe_sql_and_cardinality_evaluation() -> None:
    ads, cfg = _sample_tables()
    join = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=cfg.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        cardinality="many_to_one",
    )

    uniq_sql = build_key_uniqueness_sql(cfg, ["project_id"])
    assert (
        "COUNT(DISTINCT CASE WHEN r.`project_id` IS NOT NULL THEN r.`project_id` END)" in uniq_sql
    )
    assert "`tianji_bi`.`config_roi`" in uniq_sql

    # Composite key uses UNHEX('1F') on Doris and CHAR(31 USING utf8mb4) on MySQL.
    comp_sql = build_key_uniqueness_sql(cfg, ["project_id", "country_code"], dialect="doris")
    assert (
        "CONCAT_WS(UNHEX('1F'), CAST(r.`project_id` AS CHAR), CAST(r.`country_code` AS CHAR))"
        in comp_sql
    )
    mysql_comp_sql = build_key_uniqueness_sql(cfg, ["project_id", "country_code"], dialect="mysql")
    assert "CHAR(31 USING utf8mb4)" in mysql_comp_sql

    # Partition-scoped uniqueness SQL preserves 1-day filter for left_join_1d one_to_one checks.
    part_uniq_sql, part_params = build_partitioned_key_uniqueness_sql(
        ads, ["project_id"], partition_date="2026-12-26"
    )
    assert "_dp_base.`stat_date` = %s" in part_uniq_sql
    assert part_params == ("2026-12-26",)

    dup_sql = build_duplicate_key_samples_sql(cfg, ["project_id"], limit=5)
    assert "HAVING COUNT(*) > 1 ORDER BY dup_cnt DESC LIMIT 5" in dup_sql

    # Clean many_to_one passes.
    ok_res = evaluate_uniqueness_join_probe(
        join=join, right_total_rows=10, right_null_key_rows=0, right_distinct_keys=10
    )
    assert ok_res.right_key_unique is True
    assert ok_res.fanout_detected is False
    assert ok_res.matches_declared is True

    # Duplicate right key fails many_to_one with reverse-direction hint & samples.
    bad_res = evaluate_uniqueness_join_probe(
        join=join,
        right_total_rows=12,
        right_null_key_rows=0,
        right_distinct_keys=10,
        duplicate_samples=[DuplicateKeySample(key_values={"project_id": 101}, duplicate_count=3)],
    )
    assert bad_res.right_key_unique is False
    assert bad_res.fanout_detected is True
    assert bad_res.matches_declared is False
    assert "方向" in bad_res.message
    assert len(bad_res.duplicate_samples) == 1

    # one_to_one fails when right is unique but left has duplicates.
    one_to_one_join = join.model_copy(update={"cardinality": "one_to_one"})
    left_dup = evaluate_uniqueness_join_probe(
        join=one_to_one_join,
        right_total_rows=10,
        right_null_key_rows=0,
        right_distinct_keys=10,
        left_total_rows=20,
        left_null_key_rows=0,
        left_distinct_keys=10,
    )
    assert left_dup.probe_mode == "both_uniqueness"
    assert left_dup.right_key_unique is True
    assert left_dup.left_key_unique is False
    assert left_dup.matches_declared is False
    assert "左表" in left_dup.message


def test_extra_condition_classification_and_1d_left_join_sql() -> None:
    ads, cfg = _sample_tables()
    right_only = analyze_extra_condition(
        "r.status = 'active'", left_table_ref=ads.table_ref, right_table_ref=cfg.table_ref
    )
    assert right_only.is_cross_table is False
    assert right_only.right_columns == frozenset({"status"})
    assert right_only.right_only_sql is not None

    cross = analyze_extra_condition(
        "ads_daily.stat_date BETWEEN config_roi.start_date AND config_roi.end_date",
        left_table_ref=ads.table_ref,
        right_table_ref=cfg.table_ref,
    )
    assert cross.is_cross_table is True
    assert cross.left_columns == frozenset({"stat_date"})
    assert cross.right_columns == frozenset({"start_date", "end_date"})
    assert "l.stat_date" in cross.join_sql
    assert "r.start_date" in cross.join_sql

    join = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=cfg.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        extra_condition="l.stat_date BETWEEN r.start_date AND r.end_date",
        cardinality="many_to_one",
    )
    left_sql, left_params, joined_sql, joined_params = build_left_join_fanout_sql(
        left_table=ads, right_table=cfg, join=join, partition_date="2026-12-26"
    )
    assert "`stat_date` = %s" in left_sql
    assert "is_deleted = 0" in left_sql
    assert left_params == ("2026-12-26",)
    assert "LEFT JOIN" in joined_sql
    assert joined_params == ("2026-12-26",)

    no_fanout = evaluate_left_join_fanout_probe(
        join=join, left_rows=100, joined_rows=100, partition_date="2026-12-26"
    )
    assert no_fanout.fanout_detected is False
    assert no_fanout.matches_declared is True

    fanout = evaluate_left_join_fanout_probe(
        join=join, left_rows=100, joined_rows=180, partition_date="2026-12-26"
    )
    assert fanout.fanout_detected is True
    assert fanout.matches_declared is False


def test_select_changed_metrics_and_smoke_sql() -> None:
    ads, _ = _sample_tables()
    spend_v1 = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="广告花费",
        unit="USD",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(cost_micros) / 1000000.0")],
    )
    clicks_v1 = SingleMetricAsset(
        domain_code="realtime",
        code="clicks_cnt",
        name="点击数",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(clicks)")],
    )
    # Only rename clicks_cnt (unchanged calculation); alter ad_spend formula; add ctr.
    spend_v2 = spend_v1.model_copy(
        update={
            "routes": [
                MetricRoute(
                    table_ref=ads.table_ref,
                    expression="SUM(cost_micros) / 10000.0",
                    filter="country_code = 'US'",
                )
            ]
        }
    )
    clicks_v2 = clicks_v1.model_copy(update={"name": "总点击量", "synonyms": ["点击"]})
    ctr_v2 = SingleMetricAsset(
        domain_code="realtime",
        code="ctr",
        name="点击率",
        additivity="non_additive",
        routes=[
            MetricRoute(
                table_ref=ads.table_ref, expression="SUM(clicks) / NULLIF(SUM(impressions), 0)"
            )
        ],
    )

    changed, skipped = select_changed_metrics([spend_v2, clicks_v2, ctr_v2], [spend_v1, clicks_v1])
    assert skipped == 1
    assert [(m.code, kind) for m, kind in changed] == [("ad_spend", "modified"), ("ctr", "added")]
    assert len(select_changed_routes(spend_v2, spend_v1)) == 1

    smoke_sql, params = build_metric_route_smoke_sql(
        ads, spend_v2.routes[0], partition_date="2026-12-26"
    )
    assert "AS metric_value, COUNT(*) AS row_count" in smoke_sql
    assert "_dp_smoke.`stat_date` = %s" in smoke_sql
    assert "is_deleted = 0" in smoke_sql
    assert "country_code = 'US'" in smoke_sql
    assert params == ("2026-12-26",)

    # Unpartitioned table omits partition filter.
    _, cfg = _sample_tables()
    unpart_sql, unpart_params = build_metric_route_smoke_sql(
        cfg, MetricRoute(table_ref=cfg.table_ref, expression="COUNT(*)"), partition_date=None
    )
    assert "WHERE" not in unpart_sql
    assert unpart_params == ()

    # Case-sensitive literal fix ('us' -> 'US') MUST NOT be skipped by select_changed_metrics,
    # and table-qualified expressions/filters rewrite qualifiers cleanly to '_dp_smoke'.
    case_v1 = spend_v1.model_copy(
        update={
            "routes": [
                MetricRoute(
                    table_ref=ads.table_ref,
                    expression="SUM(ads_daily.cost_micros)",
                    filter="country_code = 'us'",
                )
            ]
        }
    )
    case_v2 = case_v1.model_copy(
        update={
            "routes": [
                MetricRoute(
                    table_ref=ads.table_ref,
                    expression="SUM(ads_daily.cost_micros)",
                    filter="country_code = 'US'",
                )
            ]
        }
    )
    changed_case, skipped_case = select_changed_metrics([case_v2], [case_v1])
    assert skipped_case == 0
    assert len(changed_case) == 1

    qual_ads = ads.model_copy(update={"default_filter": "ads_daily.is_deleted = 0"})
    qual_sql, _ = build_metric_route_smoke_sql(
        qual_ads, case_v2.routes[0], partition_date="2026-12-26"
    )
    assert "_dp_smoke.cost_micros" in qual_sql
    assert "_dp_smoke.is_deleted = 0" in qual_sql
    assert "ads_daily.cost_micros" not in qual_sql

    # Parameter placeholder '?' must be rejected in parse_safe_expression.
    with pytest.raises(ValueError, match="placeholder"):
        parse_safe_expression("country_code = ?")


@pytest.mark.parametrize(
    ("old_type", "new_type", "expected_breaking"),
    [
        # Safe widening (NOT breaking)
        ("varchar(50)", "varchar(255)", False),
        ("varchar(50)", "string", False),
        ("int", "bigint", False),
        ("bigint", "largeint", False),
        ("decimal(18,2)", "decimal(22,6)", False),
        ("float", "double", False),
        ("date", "datetime", False),
        ("array<int>", "array<bigint>", False),
        ("array<decimal(18, 2)>", "array<decimal(22, 6)>", False),
        ("map<varchar(10), decimal(18, 2)>", "map<varchar(10), decimal(22, 6)>", False),
        ("struct<a:int, b:varchar(10)>", "struct<a:bigint, b:varchar(50)>", False),
        ("int(11) unsigned", "bigint(20)", False),
        ("bigint", "decimal(22, 2)", False),
        ("int(11)", "bigint(20) unsigned", False),
        # Cross-family & narrowing (BREAKING)
        ("bigint", "varchar(64)", True),
        ("varchar(64)", "bigint", True),
        ("date", "int", True),
        ("datetime", "date", True),
        ("bigint", "int", True),
        ("bigint unsigned", "bigint", True),
        ("bigint", "decimal(5, 2)", True),
        ("decimal(18, 2)", "decimal(20)", True),
        ("decimal(18,2)", "bigint", True),
        ("decimal(18,2)", "decimal(16,2)", True),
        ("decimal(18,4)", "decimal(20,2)", True),
        ("double", "float", True),
        ("varchar(255)", "varchar(50)", True),
        ("string", "varchar(100)", True),
        ("array<bigint>", "map<string,bigint>", True),
        ("array<bigint>", "array<string>", True),
        ("array<int>", "array", True),
        ("struct<a:int>", "struct<b:int>", True),
        ("bitmap", "hll", True),
        ("boolean", "varchar(10)", True),
    ],
)
def test_type_compatibility_matrix(old_type: str, new_type: str, expected_breaking: bool) -> None:
    assert is_type_change_breaking(old_type, new_type) is expected_breaking


def test_db_error_detection_and_table_drift_diff() -> None:
    assert is_schema_drift_db_error(error_code=1054) is True
    assert is_schema_drift_db_error(error_code=1146) is True
    assert (
        is_schema_drift_db_error(error_message="Unknown column 'cost_micros' in 'field list'")
        is True
    )
    assert (
        is_schema_drift_db_error(error_message="Table 'tianji_bi.ads_daily' doesn't exist") is True
    )
    assert (
        is_schema_drift_db_error(error_code=1317, error_message="Query execution was interrupted")
        is False
    )

    baseline = (
        PhysicalColumnInfo("stat_date", "date", "date", False, True),
        PhysicalColumnInfo("clicks", "int", "int(11)", False, False),
        PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False),
        PhysicalColumnInfo("country_name", "varchar", "varchar(50)", True, False),
    )
    live = (
        PhysicalColumnInfo("stat_date", "date", "date", False, True),
        PhysicalColumnInfo("clicks", "bigint", "bigint(20)", False, False),  # safe widening
        PhysicalColumnInfo("country_name", "varchar", "varchar(255)", True, False),  # safe widening
        PhysicalColumnInfo("extra_col", "string", "string", True, False),  # added column
    )
    drifts = detect_table_drifts("doris_main:tianji_bi.ads_daily", baseline, live)
    assert len(drifts) == 1
    assert drifts[0].drift_kind == "column_dropped"
    assert drifts[0].column_name == "cost_micros"

    assert (
        extract_baseline_type_from_detail(
            "物理列 clicks 类型发生不兼容变更 (bigint -> varchar(64))"
        )
        == "bigint"
    )
    assert (
        extract_baseline_type_from_detail(
            "物理列 tags 类型发生不兼容变更 (array<varchar(50)> -> array<int>)（影响指标 x）"
        )
        == "array<varchar(50)>"
    )
    assert (
        extract_baseline_type_from_detail(
            "物理列 info 类型发生不兼容变更 (struct<a:int, b:string> -> varchar(50))"
        )
        == "struct<a:int, b:string>"
    )
    assert (
        extract_baseline_type_from_detail(
            "物理列 uid 类型发生不兼容变更 (int(11) unsigned -> varchar(50))"
        )
        == "int(11) unsigned"
    )


def test_column_level_drift_tracing_isolates_healthy_sibling_metrics() -> None:
    ads = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    country = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.country_info",
        name="国家码表",
        category="dictionary",
    )
    domain = DomainAsset(
        code="realtime",
        name="实时投放",
        table_refs=[ads.table_ref, country.table_ref],
    )
    ad_spend = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="广告花费",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(cost_micros) / 1000000.0")],
    )
    clicks_cnt = SingleMetricAsset(
        domain_code="realtime",
        code="clicks_cnt",
        name="点击数",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(clicks)")],
    )
    roas = CompositeMetricAsset(
        domain_code="realtime",
        code="roas",
        name="广告ROAS",
        additivity="non_additive",
        depends_on_tables=[ads.table_ref],
        depends_on_metrics=["ad_spend"],
        algorithm="收入除以广告花费",
        reference_sql=(
            "SELECT SUM(revenue) / NULLIF(SUM(cost_micros) / 1000000.0, 0) FROM tianji_bi.ads_daily"
        ),
    )
    join = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=country.table_ref,
        on=[JoinCondition(left_column="country_code", right_column="country_code")],
        cardinality="many_to_one",
    )
    anchor = ValueAnchorAsset(
        table_ref=ads.table_ref,
        column_name="country_code",
        raw_value="US",
        label="美国",
    )
    vq_spend = VerifiedQueryAsset(
        domain_code="realtime",
        code="top_country_spend",
        question="各国花费排名",
        sql=(
            "SELECT c.country_name, SUM(a.cost_micros) / 1000000.0 AS spend "
            "FROM tianji_bi.ads_daily AS a "
            "JOIN tianji_bi.country_info AS c ON a.country_code = c.country_code "
            "GROUP BY c.country_name"
        ),
    )
    vq_clicks = VerifiedQueryAsset(
        domain_code="realtime",
        code="daily_clicks",
        question="每日点击数",
        sql="SELECT a.stat_date, SUM(a.clicks) FROM tianji_bi.ads_daily AS a GROUP BY a.stat_date",
    )

    pkg = build_release_package(
        "realtime",
        [
            AssetRecord(domain),
            AssetRecord(ads),
            AssetRecord(country),
            AssetRecord(ColumnAsset(table_ref=ads.table_ref, column_name="stat_date", name="日期")),
            AssetRecord(
                ColumnAsset(table_ref=ads.table_ref, column_name="cost_micros", name="花费")
            ),
            AssetRecord(ColumnAsset(table_ref=ads.table_ref, column_name="clicks", name="点击")),
            AssetRecord(
                ColumnAsset(table_ref=ads.table_ref, column_name="country_code", name="国家码")
            ),
            AssetRecord(
                ColumnAsset(table_ref=country.table_ref, column_name="country_code", name="国家码")
            ),
            AssetRecord(
                ColumnAsset(table_ref=country.table_ref, column_name="country_name", name="国家名")
            ),
            AssetRecord(ad_spend),
            AssetRecord(clicks_cnt),
            AssetRecord(roas),
            AssetRecord(join),
            AssetRecord(anchor),
            AssetRecord(vq_spend),
            AssetRecord(vq_clicks),
        ],
    )

    # Multi-table column extraction isolates table aliases accurately.
    assert extract_query_columns_for_table(vq_spend.sql, ads.table_ref) == {
        "cost_micros",
        "country_code",
    }
    assert extract_query_columns_for_table(vq_spend.sql, country.table_ref) == {
        "country_name",
        "country_code",
    }

    # Dropping cost_micros hits ad_spend, roas, and vq_spend — never clicks_cnt or vq_clicks.
    impacts = find_drifted_release_assets(
        pkg,
        [
            PhysicalColumnDrift(
                table_ref=ads.table_ref,
                drift_kind="column_dropped",
                column_name="cost_micros",
            )
        ],
    )
    hit_keys = {(imp.asset_type, imp.asset_key) for imp in impacts}
    assert hit_keys == {
        (AssetType.METRIC, "realtime|ad_spend"),
        (AssetType.METRIC, "realtime|roas"),
        (AssetType.VERIFIED_QUERY, "realtime|top_country_spend"),
    }

    # Dropping country_code hits join, value_anchor, and vq_spend — never ad_spend or clicks_cnt.
    impacts_cc = find_drifted_release_assets(
        pkg,
        [
            PhysicalColumnDrift(
                table_ref=ads.table_ref,
                drift_kind="column_dropped",
                column_name="country_code",
            )
        ],
    )
    hit_cc = {(imp.asset_type, imp.asset_key, imp.domain_code) for imp in impacts_cc}
    assert (AssetType.VALUE_ANCHOR, f"{ads.table_ref}|country_code|US", None) in hit_cc
    assert (AssetType.VERIFIED_QUERY, "realtime|top_country_spend", "realtime") in hit_cc
    assert any(t is AssetType.JOIN and dom is None for t, _, dom in hit_cc)
    assert all("clicks_cnt" not in key and "ad_spend" not in key for _, key, _ in hit_cc)

    # detect_missing_release_columns finds missing referenced columns against live column snapshots.
    live_without_cost = (
        PhysicalColumnInfo("stat_date", "date", "date", False, True),
        PhysicalColumnInfo("clicks", "bigint", "bigint", False, False),
        PhysicalColumnInfo("country_code", "varchar", "varchar(16)", False, False),
        PhysicalColumnInfo("revenue", "decimal", "decimal(18,2)", False, False),
    )
    missing = detect_missing_release_columns(pkg, {ads.table_ref: live_without_cost})
    assert [(m.table_ref, m.drift_kind, m.column_name) for m in missing] == [
        (ads.table_ref, "column_dropped", "cost_micros")
    ]


def test_cte_subquery_order_alias_and_unqualified_extra_condition_no_false_positives() -> None:
    ads = TableAsset(
        datasource="doris_main",
        table_fqn="bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    orders = TableAsset(
        datasource="doris_main",
        table_fqn="bi.orders_daily",
        name="订单日表",
        category="business",
    )
    domain = DomainAsset(code="growth", name="增长", table_refs=[ads.table_ref, orders.table_ref])
    comp = CompositeMetricAsset(
        domain_code="growth",
        code="cte_roas",
        name="CTE ROAS",
        additivity="non_additive",
        depends_on_tables=[ads.table_ref, orders.table_ref],
        algorithm="CTE聚合后相除",
        reference_sql=(
            "WITH spend AS (SELECT project_id, SUM(cost_micros) AS total_spend "
            "FROM bi.ads_daily GROUP BY project_id), "
            "rev AS (SELECT project_id, SUM(revenue_usd) AS total_rev "
            "FROM bi.orders_daily WHERE status = 'paid' GROUP BY project_id) "
            "SELECT s.project_id, r.total_rev / NULLIF(s.total_spend, 0) AS roas "
            "FROM spend AS s JOIN rev AS r ON s.project_id = r.project_id ORDER BY roas DESC"
        ),
    )
    vq_alias = VerifiedQueryAsset(
        domain_code="growth",
        code="top_projects",
        question="花费排名",
        sql=(
            "SELECT project_id, SUM(cost_micros) AS total_spend "
            "FROM bi.ads_daily GROUP BY project_id ORDER BY total_spend DESC"
        ),
    )
    vq_subq = VerifiedQueryAsset(
        domain_code="growth",
        code="subq_join",
        question="子查询关联",
        sql=(
            "SELECT a.project_id, b.revenue_usd FROM bi.ads_daily AS a "
            "JOIN (SELECT project_id, revenue_usd, status FROM bi.orders_daily) AS b "
            "ON a.project_id = b.project_id"
        ),
    )
    join_unqual = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=orders.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        extra_condition="l.stat_date BETWEEN start_date AND end_date",
        cardinality="many_to_one",
    )
    pkg = build_release_package(
        "growth",
        [
            AssetRecord(domain),
            AssetRecord(ads),
            AssetRecord(orders),
            AssetRecord(ColumnAsset(table_ref=ads.table_ref, column_name="stat_date", name="日")),
            AssetRecord(ColumnAsset(table_ref=ads.table_ref, column_name="project_id", name="项")),
            AssetRecord(ColumnAsset(table_ref=ads.table_ref, column_name="cost_micros", name="费")),
            AssetRecord(
                ColumnAsset(table_ref=orders.table_ref, column_name="project_id", name="项")
            ),
            AssetRecord(
                ColumnAsset(table_ref=orders.table_ref, column_name="revenue_usd", name="收")
            ),
            AssetRecord(ColumnAsset(table_ref=orders.table_ref, column_name="status", name="状")),
            AssetRecord(
                ColumnAsset(table_ref=orders.table_ref, column_name="start_date", name="始")
            ),
            AssetRecord(ColumnAsset(table_ref=orders.table_ref, column_name="end_date", name="终")),
            AssetRecord(comp),
            AssetRecord(vq_alias),
            AssetRecord(vq_subq),
            AssetRecord(join_unqual),
        ],
    )

    live_cols = {
        ads.table_ref: (
            PhysicalColumnInfo("stat_date", "date", "date", False, True),
            PhysicalColumnInfo("project_id", "bigint", "bigint", False, True),
            PhysicalColumnInfo("cost_micros", "bigint", "bigint", False, False),
            PhysicalColumnInfo("status", "varchar", "varchar(16)", True, False),
        ),
        orders.table_ref: (
            PhysicalColumnInfo("project_id", "bigint", "bigint", False, True),
            PhysicalColumnInfo("revenue_usd", "decimal", "decimal(18,2)", False, False),
            PhysicalColumnInfo("status", "varchar", "varchar(16)", True, False),
            PhysicalColumnInfo("start_date", "date", "date", False, False),
            PhysicalColumnInfo("end_date", "date", "date", False, False),
        ),
    }
    # 1) Completely healthy tables MUST emit zero missing-column drifts.
    assert detect_missing_release_columns(pkg, live_cols) == []

    # 2) Dropping ads_daily.status MUST NOT taint cte_roas/subq_join (only read orders.status).
    impacts = find_drifted_release_assets(
        pkg,
        [
            PhysicalColumnDrift(
                table_ref=ads.table_ref, drift_kind="column_dropped", column_name="status"
            )
        ],
    )
    assert impacts == []

    # 3) Cross-DB same-short-name tables resolve db.table qualifiers & reject unknown qualifiers.
    ods_ord = TableAsset(
        datasource="doris_main", table_fqn="ods.orders", name="ODS订单", category="business"
    )
    dim_ord = TableAsset(
        datasource="doris_main", table_fqn="dim.orders", name="DIM订单", category="dictionary"
    )
    j_db = JoinAsset(
        left_table_ref=ods_ord.table_ref,
        right_table_ref=dim_ord.table_ref,
        on=[JoinCondition(left_column="id", right_column="id")],
        extra_condition="ods.orders.dt BETWEEN dim.orders.start_dt AND dim.orders.end_dt",
        cardinality="many_to_one",
    )
    _, _, joined_sql, _ = build_left_join_fanout_sql(
        left_table=ods_ord, right_table=dim_ord, join=j_db
    )
    assert "l.dt BETWEEN r.start_dt AND r.end_dt" in joined_sql

    j_bad_alias = j_db.model_copy(update={"extra_condition": "x.dt = y.dt"})
    with pytest.raises(ValueError, match="无法识别的表别名"):
        build_left_join_fanout_sql(left_table=ods_ord, right_table=dim_ord, join=j_bad_alias)
