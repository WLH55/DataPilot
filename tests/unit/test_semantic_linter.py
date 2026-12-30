"""Offline unit tests for static linting and SQL AST safety helpers."""

from __future__ import annotations

import pytest

from datapilot.semantic.assets import (
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
)
from datapilot.semantic.linter import (
    extract_table_refs,
    lint_domain_records,
    parse_safe_expression,
    parse_safe_query,
)
from datapilot.semantic.release import AssetRecord

T_ADS = "doris_main:tianji_bi.ads_daily"
T_PROJ = "doris_main:tianji_bi.projects"
T_OTHER = "mysql_bi:tianji_bi.monthly_summary"


def _healthy_records() -> list[AssetRecord]:
    return [
        AssetRecord(DomainAsset(code="realtime", name="实时看板", table_refs=[T_ADS, T_PROJ])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="日表",
                category="business",
                partition_column="stat_date",
                default_filter="is_deleted = 0",
            )
        ),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.projects",
                name="项目表",
                category="dictionary",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="stat_date", name="统计日期")),
        AssetRecord(
            ColumnAsset(
                table_ref=T_ADS,
                column_name="cost_micros",
                name="花费微美元",
                conversion_hint="cost_micros / 1000000.0",
                unit="USD",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="asset_type", name="素材类型")),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="project_id", name="项目ID")),
        AssetRecord(ColumnAsset(table_ref=T_PROJ, column_name="id", name="主键")),
        AssetRecord(
            ValueAnchorAsset(table_ref=T_ADS, column_name="asset_type", raw_value="2", label="视频")
        ),
        AssetRecord(
            JoinAsset(
                scope=None,
                left_table_ref=T_ADS,
                right_table_ref=T_PROJ,
                on=[JoinCondition(left_column="project_id", right_column="id")],
                cardinality="many_to_one",
            )
        ),
        AssetRecord(
            SingleMetricAsset(
                domain_code="realtime",
                code="ad_spend",
                name="广告消耗",
                unit="USD",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=T_ADS,
                        expression="SUM(cost_micros) / 1000000.0",
                        dimensions=["stat_date"],
                    )
                ],
            )
        ),
        AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="organic",
                name="自然量",
                description="自然流量说明",
                sql_condition="project_id = 0",
                bound_table_refs=[T_ADS],
                bound_metric_codes=["ad_spend"],
            )
        ),
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="daily_spend",
                question="昨天花费",
                sql=(
                    "SELECT stat_date, SUM(cost_micros) FROM tianji_bi.ads_daily GROUP BY stat_date"
                ),
            )
        ),
    ]


def test_healthy_module_passes_with_zero_issues() -> None:
    report = lint_domain_records("realtime", _healthy_records())
    assert report.ok
    assert report.errors == ()
    assert report.warnings == ()


def test_missing_and_disabled_domain_or_table_error_messages() -> None:
    missing = lint_domain_records("absent", [])
    assert [i.message for i in missing.errors] == ["missing domain: absent"]

    disabled_domain = lint_domain_records(
        "realtime",
        [AssetRecord(DomainAsset(code="realtime", name="实时", table_refs=[]), status="disabled")],
    )
    assert [i.message for i in disabled_domain.errors] == ["disabled domain: realtime"]

    disabled_table = lint_domain_records(
        "realtime",
        [
            AssetRecord(DomainAsset(code="realtime", name="实时", table_refs=[T_ADS, T_OTHER])),
            AssetRecord(
                TableAsset(
                    datasource="doris_main",
                    table_fqn="tianji_bi.ads_daily",
                    name="日表",
                    category="business",
                    partition_column="stat_date",
                ),
                status="disabled",
            ),
            AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="stat_date", name="日期")),
        ],
    )
    assert {i.message for i in disabled_table.errors} == {
        f"disabled table: {T_ADS}",
        f"missing table: {T_OTHER}",
    }


def test_strict_column_references_catch_missing_or_disabled_columns() -> None:
    records = _healthy_records()
    # Drop stat_date (referenced by partition_column and route.dimensions) and disable id.
    filtered = [
        rec
        for rec in records
        if not (isinstance(rec.asset, ColumnAsset) and rec.asset.column_name == "stat_date")
    ]
    updated = [
        AssetRecord(rec.asset, status="disabled")
        if isinstance(rec.asset, ColumnAsset) and rec.asset.column_name == "id"
        else rec
        for rec in filtered
    ]
    report = lint_domain_records("realtime", updated)
    codes = {i.code for i in report.errors}
    assert "missing_partition_column" in codes
    assert "missing_route_dimension" in codes
    assert "missing_join_column" in codes


def test_route_rule_and_composite_metric_reference_and_cycle_checks() -> None:
    records = _healthy_records()
    records.extend(
        [
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="bad_routes",
                    name="重复与越界路由",
                    unit="USD",
                    additivity="additive",
                    routes=[
                        MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros)"),
                        MetricRoute(table_ref=T_ADS, expression="COUNT(1)"),
                        MetricRoute(table_ref=T_OTHER, expression="SUM(cost)"),
                    ],
                )
            ),
            AssetRecord(
                CompositeMetricAsset(
                    domain_code="realtime",
                    code="m_self",
                    name="自依赖",
                    unit="ratio",
                    additivity="non_additive",
                    depends_on_metrics=["m_self"],
                    algorithm="self",
                    reference_sql="SELECT 1",
                )
            ),
            AssetRecord(
                CompositeMetricAsset(
                    domain_code="realtime",
                    code="m_a",
                    name="指标A",
                    unit="ratio",
                    additivity="non_additive",
                    depends_on_tables=[T_OTHER],
                    depends_on_metrics=["m_b", "nonexistent"],
                    algorithm="a",
                    reference_sql="SELECT 1",
                )
            ),
            AssetRecord(
                CompositeMetricAsset(
                    domain_code="realtime",
                    code="m_b",
                    name="指标B",
                    unit="ratio",
                    additivity="non_additive",
                    depends_on_metrics=["m_c"],
                    algorithm="b",
                    reference_sql="SELECT 1",
                )
            ),
            AssetRecord(
                CompositeMetricAsset(
                    domain_code="realtime",
                    code="m_c",
                    name="指标C",
                    unit="ratio",
                    additivity="non_additive",
                    depends_on_metrics=["m_a"],
                    algorithm="c",
                    reference_sql="SELECT 1",
                )
            ),
            AssetRecord(
                RuleAsset(
                    domain_code="realtime",
                    code="bad_rule",
                    name="越界规则",
                    description="desc",
                    bound_table_refs=[T_OTHER],
                    bound_metric_codes=["ghost"],
                )
            ),
        ]
    )
    report = lint_domain_records("realtime", records)
    codes = {i.code for i in report.errors}
    assert "duplicate_metric_route" in codes
    assert "route_table_out_of_domain" in codes
    assert "metric_table_out_of_domain" in codes
    assert "missing_metric_dependency" in codes
    assert "metric_cycle" in codes
    assert "rule_table_out_of_domain" in codes
    assert "missing_rule_metric" in codes
    cycle_msgs = [i.message for i in report.errors if i.code == "metric_cycle"]
    assert any("m_self -> m_self" in msg for msg in cycle_msgs)
    assert any("m_a -> m_b -> m_c -> m_a" in msg for msg in cycle_msgs)


def test_synonym_normalization_collision_and_blank_synonym() -> None:
    records = _healthy_records()
    records.append(
        AssetRecord(
            SingleMetricAsset(
                domain_code="realtime",
                code="total_cost",
                name="总成本",
                synonyms=["  广告消耗  ", "   "],
                unit="USD",
                additivity="additive",
                routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros)")],
            )
        )
    )
    records.append(
        AssetRecord(
            ValueAnchorAsset(
                table_ref=T_ADS,
                column_name="asset_type",
                raw_value="4",
                label="图片",
                synonyms=["视频"],
            )
        )
    )
    report = lint_domain_records("realtime", records)
    codes = [i.code for i in report.errors]
    assert codes.count("blank_synonym") == 1
    assert codes.count("synonym_collision") == 2


def test_sql_safety_helpers_and_linter_rules() -> None:
    # Safe expression with trailing line comment must pass.
    parse_safe_expression("1 = 1 -- safe note")
    parse_safe_query("WITH c AS (SELECT 1 AS a) SELECT a FROM c")

    for bad_expr in [
        "1=1; DROP TABLE x",
        "1) UNION SELECT 2 --",
        "SLEEP(5)",
        "LOAD_FILE('/etc/passwd')",
        "GET_LOCK('a', 1)",
        "1 + (SELECT 1 FROM local('file_path'='/etc/passwd'))",
        "CASE WHEN (SELECT 1 FROM t) > 0 THEN 1 ELSE 0 END",
        "SUM(cost_micros",
    ]:
        with pytest.raises(ValueError):
            parse_safe_expression(bad_expr)

    for bad_query in [
        "DELETE FROM tianji_bi.ads_daily",
        "SELECT 1; SELECT 2",
        "SELECT SLEEP(1)",
        "SELECT 1 INTO OUTFILE '/tmp/x'",
        "SELECT * FROM local('file_path'='/etc/passwd')",
        "SELECT * FROM s3('uri'='s3://b/k')",
        "SELECT * FROM mysql('host'='x','user'='u','password'='p')",
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM (EXPLAIN SELECT 1) AS x",
        "SELECT /*+ SET_VAR(query_timeout=1) */ 1",
        "SELECT FROM",
    ]:
        with pytest.raises(ValueError):
            parse_safe_query(bad_query)

    # CTE alias must not appear in extracted physical tables; 3-part catalog.db.tbl preserved.
    extracted = extract_table_refs(
        "WITH tmp AS (SELECT * FROM cat.dw.ads_daily) SELECT * FROM tmp JOIN projects p"
    )
    assert set(extracted) == {("cat.dw", "ads_daily"), (None, "projects")}


def test_privacy_checks_are_table_scoped() -> None:
    records = _healthy_records()
    records.extend(
        [
            AssetRecord(
                ColumnAsset(table_ref=T_ADS, column_name="phone", name="手机号", privacy="pii")
            ),
            AssetRecord(
                ColumnAsset(
                    table_ref=T_PROJ, column_name="phone", name="客服电话", privacy="normal"
                )
            ),
            AssetRecord(
                ValueAnchorAsset(table_ref=T_ADS, column_name="phone", raw_value="1", label="测试")
            ),
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="proj_phone_cnt",
                    name="项目电话数",
                    unit="count",
                    additivity="additive",
                    routes=[MetricRoute(table_ref=T_PROJ, expression="COUNT(phone)")],
                )
            ),
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="ads_phone_cnt",
                    name="投放电话数",
                    unit="count",
                    additivity="additive",
                    routes=[
                        MetricRoute(
                            table_ref=T_ADS,
                            expression="COUNT(t.phone)",
                            filter="other_db.ads_daily.phone IS NOT NULL",
                        )
                    ],
                )
            ),
        ]
    )
    report = lint_domain_records("realtime", records)
    privacy_errors = [i for i in report.errors if i.category == "privacy_and_unit"]
    keys = {(i.code, i.asset_key) for i in privacy_errors}
    assert ("privacy_value_anchor", f"{T_ADS}|phone|1") in keys
    assert ("privacy_column_referenced", "realtime|ads_phone_cnt") in keys
    # T_PROJ.phone is normal; explicit other_db.ads_daily.phone does not trigger T_ADS.phone.
    assert not any(i.asset_key == "realtime|proj_phone_cnt" for i in privacy_errors)
    assert not any("routes[0].filter" in i.message for i in privacy_errors)


def test_unit_and_partition_gaps_are_warnings_only() -> None:
    records = _healthy_records()
    updated: list[AssetRecord] = []
    for rec in records:
        if isinstance(rec.asset, TableAsset) and rec.asset.table_ref == T_ADS:
            updated.append(AssetRecord(rec.asset.model_copy(update={"partition_column": None})))
        elif isinstance(rec.asset, ColumnAsset) and rec.asset.column_name == "cost_micros":
            updated.append(AssetRecord(rec.asset.model_copy(update={"unit": None})))
        elif isinstance(rec.asset, SingleMetricAsset) and rec.asset.code == "ad_spend":
            updated.append(AssetRecord(rec.asset.model_copy(update={"unit": None})))
        else:
            updated.append(rec)

    report = lint_domain_records("realtime", updated)
    assert report.ok
    assert not report.has_errors
    assert {i.code for i in report.warnings} == {
        "missing_partition_column_warning",
        "missing_column_unit",
        "missing_metric_unit",
    }


def test_linter_blocks_executable_comments_and_trailing_hints() -> None:
    assert parse_safe_query("SELECT '/*! safe literal */' AS tag FROM tianji_bi.ads_daily")

    for bad_query in (
        "SELECT stat_date FROM tianji_bi.ads_daily /*!50000 UNION SELECT 1 */",
        "SELECT stat_date FROM tianji_bi.ads_daily /*+ SET_VAR(query_timeout=999999) */",
    ):
        with pytest.raises(ValueError, match="executable comment"):
            parse_safe_query(bad_query)

    for bad_expr in (
        "SUM(cost_micros) /*!50000 + SLEEP(5) */",
        "cost_micros > 0 /*+ SET_VAR(exec_mem_limit=1) */",
    ):
        with pytest.raises(ValueError, match="executable comment"):
            parse_safe_expression(bad_expr)

    records = _healthy_records()
    records.append(
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="bad_hint_vq",
                question="绕过超时测试",
                sql="SELECT stat_date FROM tianji_bi.ads_daily /*+ SET_VAR(query_timeout=999) */",
            )
        )
    )
    report = lint_domain_records("realtime", records)
    assert any(
        i.category == "sql_safety" and i.asset_key == "realtime|bad_hint_vq" for i in report.errors
    )


def test_verified_query_unbound_table_emits_warning_only() -> None:
    records = _healthy_records()
    records.extend(
        [
            AssetRecord(
                VerifiedQueryAsset(
                    domain_code="realtime",
                    code="vq_unbound",
                    question="引用未绑表与异库表",
                    sql=(
                        "SELECT a.stat_date "
                        "FROM tianji_bi.other_tbl a "
                        "JOIN tianji_bi.other_tbl b ON a.id = b.id "
                        "JOIN other_db.ads_daily c ON a.stat_date = c.stat_date"
                    ),
                )
            ),
            AssetRecord(
                VerifiedQueryAsset(
                    domain_code="realtime",
                    code="vq_cte_bound",
                    question="使用 CTE 与无库名绑表",
                    sql="WITH tmp AS (SELECT stat_date FROM ads_daily) SELECT * FROM tmp",
                )
            ),
        ]
    )
    report = lint_domain_records("realtime", records)
    assert report.ok
    assert not report.has_errors
    vq_warnings = [
        i
        for i in report.warnings
        if i.category == "reference" and i.code == "verified_query_table_out_of_domain"
    ]
    assert len(vq_warnings) == 2
    assert all(i.asset_key == "realtime|vq_unbound" for i in vq_warnings)
    assert any("tianji_bi.other_tbl" in i.message for i in vq_warnings)
    assert any("other_db.ads_daily" in i.message for i in vq_warnings)

    unsafe_records = _healthy_records()
    unsafe_records.append(
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="vq_unsafe",
                question="非法写语句",
                sql="DROP TABLE tianji_bi.other_tbl",
            )
        )
    )
    unsafe_report = lint_domain_records("realtime", unsafe_records)
    assert any(
        i.code == "unsafe_sql_query" and i.asset_key == "realtime|vq_unsafe"
        for i in unsafe_report.errors
    )
    assert not any(
        i.code == "verified_query_table_out_of_domain" and i.asset_key == "realtime|vq_unsafe"
        for i in unsafe_report.warnings
    )


def test_nonstandard_chinese_unit_labels_warn_without_blocking() -> None:
    records = _healthy_records()
    records.extend(
        [
            AssetRecord(
                ColumnAsset(table_ref=T_ADS, column_name="c_usd", name="美元列", unit="美元")
            ),
            AssetRecord(
                ColumnAsset(table_ref=T_ADS, column_name="c_micro", name="微元列", unit="微元")
            ),
            AssetRecord(
                ColumnAsset(table_ref=T_ADS, column_name="c_mult", name="倍率列", unit="multiplier")
            ),
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="m_cny",
                    name="人民币花费",
                    unit="人民币",
                    additivity="additive",
                    routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros)")],
                )
            ),
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="m_pct",
                    name="中文百分比指标",
                    unit="百分比",
                    additivity="non_additive",
                    routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros)")],
                )
            ),
            AssetRecord(
                SingleMetricAsset(
                    domain_code="realtime",
                    code="m_cnt",
                    name="中文计数指标",
                    unit="次",
                    additivity="additive",
                    routes=[MetricRoute(table_ref=T_ADS, expression="COUNT(1)")],
                )
            ),
        ]
    )
    report = lint_domain_records("realtime", records)
    assert report.ok
    assert not report.has_errors
    unit_warnings = [i for i in report.warnings if i.code == "nonstandard_unit_label"]
    assert len(unit_warnings) == 5
    assert all(i.category == "privacy_and_unit" for i in unit_warnings)
    warn_by_key = {i.asset_key: i.message for i in unit_warnings}
    assert "USD" in warn_by_key[f"{T_ADS}|c_usd"]
    assert "英文国际标准码" in warn_by_key[f"{T_ADS}|c_micro"]
    assert "CNY" in warn_by_key["realtime|m_cny"]
    assert "ratio_0_1" in warn_by_key["realtime|m_pct"]
    assert "count" in warn_by_key["realtime|m_cnt"]
    assert f"{T_ADS}|c_mult" not in warn_by_key
    assert "realtime|ad_spend" not in warn_by_key
