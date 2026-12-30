"""Offline unit tests for semantic asset contracts and stable identities."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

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
    asset_type_of,
    compute_asset_key,
    extract_scope_columns,
    validate_asset,
)

ADS_TABLE_REF = "doris_main:tianji_bi.ads_google_ads_realtime_daily"
PROJECTS_TABLE_REF = "doris_main:tianji_bi.projects"


def test_all_eight_asset_types_valid_and_identities() -> None:
    domain = DomainAsset(
        code="realtime",
        name="实时看板",
        synonyms=["实时", "看板"],
        table_refs=[ADS_TABLE_REF, PROJECTS_TABLE_REF],
    )
    table = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_google_ads_realtime_daily",
        name="实时投放日表",
        synonyms=["投放日表"],
        category="business",
        grain="每个广告组每天一行",
        partition_column="stat_date",
        timezone="Asia/Shanghai",
        lookback_days=7,
        week_start=1,
    )
    column = ColumnAsset(
        table_ref=ADS_TABLE_REF,
        column_name="cost_micros",
        name="花费（微美元）",
        synonyms=["消耗"],
        conversion_hint="cost_micros / 1000000.0",
        additivity="additive",
        unit="USD",
        data_type="BIGINT",
        privacy="normal",
        rls_dimension="country",
    )
    assert column.data_type == "BIGINT"
    assert ColumnAsset(table_ref=ADS_TABLE_REF, column_name="c", name="默认类型").data_type is None
    anchor = ValueAnchorAsset(
        table_ref=ADS_TABLE_REF,
        column_name="country_name",
        raw_value="United States",
        label="美国",
        synonyms=["美区"],
    )
    join = JoinAsset(
        scope=None,
        left_table_ref=ADS_TABLE_REF,
        right_table_ref=PROJECTS_TABLE_REF,
        on=[JoinCondition(left_column="project_id", right_column="id")],
        cardinality="one_to_many",
        note="示例边",
    )
    single_metric = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="广告消耗",
        synonyms=["花费", "烧钱"],
        unit="USD",
        additivity="additive",
        routes=[MetricRoute(table_ref=ADS_TABLE_REF, expression="SUM(cost_micros) / 1000000.0")],
    )
    composite_metric = CompositeMetricAsset(
        domain_code="realtime",
        code="roas",
        name="广告投资回报率",
        unit="ratio_0_1",
        additivity="non_additive",
        depends_on_metrics=["ad_spend"],
        algorithm="总收入除以总消耗",
        reference_sql="SELECT revenue / NULLIF(spend, 0)",
    )
    rule = RuleAsset(
        domain_code="realtime",
        code="organic",
        name="自然量",
        synonyms=["自然流量"],
        description="非广告投放带来的流量",
        sql_condition="campaign_id = 0 AND ad_group_id = 0",
        bound_table_refs=[ADS_TABLE_REF],
        bound_metric_codes=["ad_spend"],
    )
    verified_query = VerifiedQueryAsset(
        domain_code="realtime",
        code="daily_spend",
        question="昨天广告消耗是多少？",
        sql="SELECT SUM(cost_micros) / 1000000.0 FROM tianji_bi.ads_google_ads_realtime_daily",
    )

    assert single_metric.routes[0].dimensions == []
    assert single_metric.routes[0].note == ""
    assert table.synonyms == ["投放日表"]
    assert table.table_ref == ADS_TABLE_REF
    assert anchor.raw_value == "United States"

    assert asset_type_of(domain) is AssetType.DOMAIN
    assert asset_type_of(table) is AssetType.TABLE
    assert asset_type_of(column) is AssetType.COLUMN
    assert asset_type_of(anchor) is AssetType.VALUE_ANCHOR
    assert asset_type_of(join) is AssetType.JOIN
    assert asset_type_of(single_metric) is AssetType.METRIC
    assert asset_type_of(composite_metric) is AssetType.METRIC
    assert asset_type_of(rule) is AssetType.RULE
    assert asset_type_of(verified_query) is AssetType.VERIFIED_QUERY

    assert compute_asset_key(domain) == "realtime"
    assert compute_asset_key(table) == ADS_TABLE_REF
    assert compute_asset_key(column) == f"{ADS_TABLE_REF}|cost_micros"
    assert compute_asset_key(anchor) == f"{ADS_TABLE_REF}|country_name|United States"
    assert compute_asset_key(join) == f"*|{ADS_TABLE_REF}(project_id)|{PROJECTS_TABLE_REF}(id)"
    assert compute_asset_key(single_metric) == "realtime|ad_spend"
    assert compute_asset_key(composite_metric) == "realtime|roas"
    assert compute_asset_key(rule) == "realtime|organic"
    assert compute_asset_key(verified_query) == "realtime|daily_spend"

    assert extract_scope_columns(domain) == ("realtime", None)
    assert extract_scope_columns(table) == (None, ADS_TABLE_REF)
    assert extract_scope_columns(column) == (None, ADS_TABLE_REF)
    assert extract_scope_columns(anchor) == (None, ADS_TABLE_REF)
    assert extract_scope_columns(join) == (None, None)
    assert extract_scope_columns(single_metric) == ("realtime", None)
    assert extract_scope_columns(rule) == ("realtime", None)
    assert extract_scope_columns(verified_query) == ("realtime", None)

    scoped_join = join.model_copy(update={"scope": "realtime"})
    assert extract_scope_columns(scoped_join) == ("realtime", None)


@pytest.mark.parametrize(
    "cardinality", ["one_to_one", "many_to_one", "one_to_many", "many_to_many"]
)
def test_join_accepts_all_four_cardinalities(cardinality: str) -> None:
    asset = validate_asset(
        AssetType.JOIN,
        {
            "left_table_ref": ADS_TABLE_REF,
            "right_table_ref": PROJECTS_TABLE_REF,
            "on": [{"left_column": "project_id", "right_column": "id"}],
            "cardinality": cardinality,
        },
    )
    assert isinstance(asset, JoinAsset)
    assert asset.cardinality == cardinality


def test_join_composite_key_normalized_and_order_preserved() -> None:
    join_ab = JoinAsset(
        scope="realtime",
        left_table_ref=ADS_TABLE_REF,
        right_table_ref=PROJECTS_TABLE_REF,
        on=[
            JoinCondition(left_column="stat_date", right_column="biz_date"),
            JoinCondition(left_column="project_id", right_column="id"),
        ],
        cardinality="many_to_one",
    )
    join_ba = JoinAsset(
        scope="realtime",
        left_table_ref=ADS_TABLE_REF,
        right_table_ref=PROJECTS_TABLE_REF,
        on=[
            JoinCondition(left_column="project_id", right_column="id"),
            JoinCondition(left_column="stat_date", right_column="biz_date"),
        ],
        cardinality="many_to_one",
    )
    assert compute_asset_key(join_ab) == compute_asset_key(join_ba)
    assert compute_asset_key(join_ab) == (
        f"realtime|{ADS_TABLE_REF}(project_id,stat_date)|{PROJECTS_TABLE_REF}(id,biz_date)"
    )
    # Original input order in content.on is preserved.
    assert [c.left_column for c in join_ab.on] == ["stat_date", "project_id"]


def test_extra_fields_rejected_on_write() -> None:
    with pytest.raises(ValidationError, match="bogus_field"):
        validate_asset(
            AssetType.METRIC,
            {
                "domain_code": "realtime",
                "code": "ad_spend",
                "name": "广告消耗",
                "additivity": "additive",
                "kind": "single",
                "routes": [{"table_ref": ADS_TABLE_REF, "expression": "SUM(cost)"}],
                "bogus_field": 123,
            },
        )
    with pytest.raises(ValidationError, match="unknown_route_key"):
        validate_asset(
            AssetType.METRIC,
            {
                "domain_code": "realtime",
                "code": "ad_spend",
                "name": "广告消耗",
                "additivity": "additive",
                "kind": "single",
                "routes": [
                    {
                        "table_ref": ADS_TABLE_REF,
                        "expression": "SUM(cost)",
                        "unknown_route_key": True,
                    }
                ],
            },
        )
    with pytest.raises(ValidationError, match="extra_col"):
        validate_asset(
            AssetType.COLUMN,
            {
                "table_ref": ADS_TABLE_REF,
                "column_name": "cost_micros",
                "name": "花费",
                "extra_col": "nope",
            },
        )


def test_metric_route_and_composite_dependency_constraints() -> None:
    with pytest.raises(ValidationError, match="routes"):
        validate_asset(
            AssetType.METRIC,
            {
                "domain_code": "realtime",
                "code": "ad_spend",
                "name": "广告消耗",
                "additivity": "additive",
                "kind": "single",
                "routes": [],
            },
        )
    with pytest.raises(ValidationError, match="depends_on_tables"):
        validate_asset(
            AssetType.METRIC,
            {
                "domain_code": "realtime",
                "code": "roas",
                "name": "ROAS",
                "additivity": "non_additive",
                "kind": "composite",
                "depends_on_tables": [],
                "depends_on_metrics": [],
                "algorithm": "收入除消耗",
                "reference_sql": "SELECT 1",
            },
        )


@pytest.mark.parametrize("bad_code", ["", "Realtime", "1abc", "my-metric", "a" * 65])
def test_invalid_code_rejected(bad_code: str) -> None:
    with pytest.raises(ValidationError):
        DomainAsset(code=bad_code, name="模块")


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "tianji_bi.ads_daily",
        "doris:db:table",
        ":db.table",
        "doris:",
        "doris:db|table",
        "doris:db table",
    ],
)
def test_invalid_table_ref_rejected(bad_ref: str) -> None:
    with pytest.raises(ValidationError):
        ColumnAsset(table_ref=bad_ref, column_name="c", name="列")


@pytest.mark.parametrize("bad_part", ["", "a|b", "a:b", "a b"])
def test_invalid_table_parts_and_column_names_rejected(bad_part: str) -> None:
    with pytest.raises(ValidationError):
        TableAsset(datasource=bad_part, table_fqn="db.t", name="表", category="business")
    with pytest.raises(ValidationError):
        TableAsset(datasource="doris", table_fqn=bad_part, name="表", category="business")
    with pytest.raises(ValidationError):
        ColumnAsset(table_ref=ADS_TABLE_REF, column_name=bad_part, name="列")


@pytest.mark.parametrize("bad_tz", ["", "UTC+8", "Not/A_Zone", "Asia/ Shanghai"])
def test_invalid_timezone_rejected(bad_tz: str) -> None:
    with pytest.raises(ValidationError, match="timezone"):
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.t",
            name="表",
            category="business",
            timezone=bad_tz,
        )


def test_blank_required_text_and_duplicate_domain_tables_rejected() -> None:
    with pytest.raises(ValidationError):
        DomainAsset(code="realtime", name="   ")
    with pytest.raises(ValidationError):
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.t",
            name="表",
            category="business",
            view_sql="   ",
        )
    with pytest.raises(ValidationError):
        ValueAnchorAsset(
            table_ref=ADS_TABLE_REF,
            column_name="asset_type",
            raw_value="   ",
            label="视频",
        )
    with pytest.raises(ValidationError):
        RuleAsset(domain_code="realtime", code="r1", name="规则", description="   ")
    with pytest.raises(ValidationError):
        VerifiedQueryAsset(domain_code="realtime", code="q1", question="  ", sql="SELECT 1")
    with pytest.raises(ValidationError):
        VerifiedQueryAsset(domain_code="realtime", code="q1", question="问法", sql="  ")
    with pytest.raises(ValidationError):
        MetricRoute(table_ref=ADS_TABLE_REF, expression="   ")
    with pytest.raises(ValidationError):
        CompositeMetricAsset(
            domain_code="realtime",
            code="c1",
            name="复合",
            additivity="non_additive",
            depends_on_tables=[ADS_TABLE_REF],
            algorithm="   ",
            reference_sql="SELECT 1",
        )
    with pytest.raises(ValidationError):
        CompositeMetricAsset(
            domain_code="realtime",
            code="c1",
            name="复合",
            additivity="non_additive",
            depends_on_tables=[ADS_TABLE_REF],
            algorithm="说明",
            reference_sql="   ",
        )
    with pytest.raises(ValidationError, match="duplicates"):
        DomainAsset(
            code="realtime",
            name="实时看板",
            table_refs=[ADS_TABLE_REF, PROJECTS_TABLE_REF, ADS_TABLE_REF],
        )


def test_validate_asset_ignore_extra_handles_top_level_and_nested() -> None:
    metric = validate_asset(
        AssetType.METRIC,
        {
            "domain_code": "realtime",
            "code": "ad_spend",
            "name": "广告消耗",
            "additivity": "additive",
            "kind": "single",
            "legacy_metric_flag": True,
            "routes": [
                {
                    "table_ref": ADS_TABLE_REF,
                    "expression": "SUM(cost_micros) / 1000000.0",
                    "legacy_priority": 99,
                }
            ],
        },
        ignore_extra=True,
    )
    assert isinstance(metric, SingleMetricAsset)
    assert metric.code == "ad_spend"

    join = validate_asset(
        AssetType.JOIN,
        {
            "left_table_ref": ADS_TABLE_REF,
            "right_table_ref": PROJECTS_TABLE_REF,
            "cardinality": "many_to_one",
            "legacy_join_probe": "ok",
            "on": [
                {
                    "left_column": "project_id",
                    "right_column": "id",
                    "legacy_op": "=",
                }
            ],
        },
        ignore_extra=True,
    )
    assert isinstance(join, JoinAsset)
    assert join.on[0].left_column == "project_id"
