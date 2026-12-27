"""Offline unit tests for read-only semantic impact analysis."""

from __future__ import annotations

import pytest

from datapilot.core.errors import NotFoundError
from datapilot.semantic.assets import (
    AssetType,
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
from datapilot.semantic.impact import analyze_impact_records
from datapilot.semantic.release import AssetRecord

T_ADS = "doris_main:tianji_bi.ads_daily"
T_ADS_MYSQL = "mysql_bi:tianji_bi.ads_daily"
T_PROJ = "doris_main:tianji_bi.projects"


def _sample_records() -> list[AssetRecord]:
    return [
        AssetRecord(DomainAsset(code="realtime", name="实时看板", table_refs=[T_ADS, T_PROJ])),
        AssetRecord(DomainAsset(code="monthly", name="经营月报", table_refs=[T_ADS_MYSQL])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="Doris日表",
                category="business",
                partition_column="stat_date",
                default_filter="is_deleted = 0",
            )
        ),
        AssetRecord(
            TableAsset(
                datasource="mysql_bi",
                table_fqn="tianji_bi.ads_daily",
                name="MySQL日表",
                category="business",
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
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="cost_micros", name="花费微美元")),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="is_deleted", name="删除标记")),
        AssetRecord(ColumnAsset(table_ref=T_ADS, column_name="project_id", name="项目ID")),
        AssetRecord(ColumnAsset(table_ref=T_PROJ, column_name="id", name="主键")),
        AssetRecord(ColumnAsset(table_ref=T_PROJ, column_name="cost_micros", name="无关同名列")),
        AssetRecord(
            ValueAnchorAsset(
                table_ref=T_ADS, column_name="project_id", raw_value="0", label="自然量"
            )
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
            SingleMetricAsset(
                domain_code="realtime",
                code="proj_cost_cnt",
                name="项目列计数",
                unit="count",
                additivity="additive",
                routes=[MetricRoute(table_ref=T_PROJ, expression="COUNT(cost_micros)")],
            )
        ),
        AssetRecord(
            CompositeMetricAsset(
                domain_code="realtime",
                code="roas",
                name="ROAS",
                unit="ratio",
                additivity="non_additive",
                depends_on_metrics=["ad_spend"],
                algorithm="rev / spend",
                reference_sql="SELECT 1",
            )
        ),
        AssetRecord(
            CompositeMetricAsset(
                domain_code="realtime",
                code="roas_index",
                name="ROAS指数",
                unit="ratio",
                additivity="non_additive",
                depends_on_metrics=["roas"],
                algorithm="roas * 100",
                reference_sql="SELECT 100",
            )
        ),
        AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="roas_note",
                name="ROAS说明",
                description="说明",
                bound_metric_codes=["roas"],
            )
        ),
        AssetRecord(
            RuleAsset(
                domain_code="realtime",
                code="disabled_rule",
                name="已停用规则",
                description="不应出现",
                bound_table_refs=[T_ADS],
            ),
            status="disabled",
        ),
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="daily_spend",
                question="昨天花费",
                sql="WITH tmp AS (SELECT * FROM tianji_bi.ads_daily) SELECT * FROM tmp",
            )
        ),
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="monthly",
                code="monthly_spend",
                question="月度花费",
                sql="SELECT * FROM tianji_bi.ads_daily",
            )
        ),
    ]


def test_table_impact_covers_recursive_composites_and_verified_queries() -> None:
    report = analyze_impact_records(AssetType.TABLE, T_ADS, _sample_records())
    by_key = {(i.asset_type, i.asset_key): i.direct for i in report.items}
    assert by_key[(AssetType.DOMAIN, "realtime")] is True
    assert by_key[(AssetType.METRIC, "realtime|ad_spend")] is True
    assert by_key[(AssetType.METRIC, "realtime|roas")] is False
    assert by_key[(AssetType.METRIC, "realtime|roas_index")] is False
    assert by_key[(AssetType.RULE, "realtime|roas_note")] is False
    assert by_key[(AssetType.VERIFIED_QUERY, "realtime|daily_spend")] is True
    # Monthly domain binds T_ADS_MYSQL (different datasource, same fqn), must NOT hit T_ADS.
    assert (AssetType.VERIFIED_QUERY, "monthly|monthly_spend") not in by_key
    # Disabled downstream rules are excluded.
    assert (AssetType.RULE, "realtime|disabled_rule") not in by_key


def test_column_impact_is_table_scoped_and_checks_table_attrs() -> None:
    records = _sample_records()
    cost_report = analyze_impact_records(AssetType.COLUMN, f"{T_ADS}|cost_micros", records)
    keys = {(i.asset_type, i.asset_key): i.direct for i in cost_report.items}
    assert keys[(AssetType.METRIC, "realtime|ad_spend")] is True
    assert keys[(AssetType.METRIC, "realtime|roas")] is False
    assert keys[(AssetType.METRIC, "realtime|roas_index")] is False
    # Same-name column on T_PROJ must NOT leak into T_ADS.cost_micros impact.
    assert (AssetType.METRIC, "realtime|proj_cost_cnt") not in keys

    del_report = analyze_impact_records(AssetType.COLUMN, f"{T_ADS}|is_deleted", records)
    assert any(i.asset_type is AssetType.TABLE and i.asset_key == T_ADS for i in del_report.items)

    proj_col_report = analyze_impact_records(AssetType.COLUMN, f"{T_ADS}|project_id", records)
    assert any(i.asset_type is AssetType.VALUE_ANCHOR for i in proj_col_report.items)
    assert any(i.asset_type is AssetType.JOIN for i in proj_col_report.items)


def test_metric_impact_handles_cycles_without_infinite_loop() -> None:
    records = [
        AssetRecord(
            CompositeMetricAsset(
                domain_code="realtime",
                code="a",
                name="A",
                unit="ratio",
                additivity="non_additive",
                depends_on_metrics=["b"],
                algorithm="b",
                reference_sql="SELECT 1",
            )
        ),
        AssetRecord(
            CompositeMetricAsset(
                domain_code="realtime",
                code="b",
                name="B",
                unit="ratio",
                additivity="non_additive",
                depends_on_metrics=["a"],
                algorithm="a",
                reference_sql="SELECT 1",
            )
        ),
    ]
    report = analyze_impact_records(AssetType.METRIC, "realtime|a", records)
    assert [(i.asset_key, i.direct) for i in report.items] == [("realtime|b", True)]


def test_missing_target_raises_not_found() -> None:
    with pytest.raises(NotFoundError):
        analyze_impact_records(AssetType.TABLE, "doris_main:missing.tbl", [])


def test_column_alias_and_three_part_catalog_table_impact() -> None:
    t_cat = "doris_main:cat.dw.ads_daily"
    records = [
        AssetRecord(DomainAsset(code="realtime", name="实时", table_refs=[t_cat])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="cat.dw.ads_daily",
                name="三段表",
                category="business",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=t_cat, column_name="cost_micros", name="花费")),
        AssetRecord(
            SingleMetricAsset(
                domain_code="realtime",
                code="spend_aliased",
                name="别名消耗",
                unit="USD",
                additivity="additive",
                routes=[MetricRoute(table_ref=t_cat, expression="SUM(t.cost_micros) / 1000000.0")],
            )
        ),
        AssetRecord(
            VerifiedQueryAsset(
                domain_code="realtime",
                code="q_cat",
                question="查询三段表",
                sql="SELECT * FROM cat.dw.ads_daily",
            )
        ),
    ]
    col_report = analyze_impact_records(AssetType.COLUMN, f"{t_cat}|cost_micros", records)
    assert any(i.asset_key == "realtime|spend_aliased" for i in col_report.items)
    tbl_report = analyze_impact_records(AssetType.TABLE, t_cat, records)
    assert any(i.asset_key == "realtime|q_cat" for i in tbl_report.items)
