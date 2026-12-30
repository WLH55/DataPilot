"""Offline unit tests for pure module-level release packaging."""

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
from datapilot.semantic.errors import PublishError
from datapilot.semantic.release import (
    PACKAGE_FORMAT_VERSION,
    AssetRecord,
    build_release_package,
    parse_release_package,
)

T1 = "doris_main:tianji_bi.ads_daily"
T2 = "doris_main:tianji_bi.projects"
T3 = "mysql_bi:tianji_bi.monthly_summary"


def _sample_records() -> list[AssetRecord]:
    return [
        AssetRecord(DomainAsset(code="mod_a", name="模块A", table_refs=[T1, T2])),
        AssetRecord(DomainAsset(code="mod_b", name="模块B", table_refs=[T3])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="日表",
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
        AssetRecord(
            TableAsset(
                datasource="mysql_bi",
                table_fqn="tianji_bi.monthly_summary",
                name="月报汇总表",
                category="business",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=T1, column_name="cost_micros", name="花费")),
        AssetRecord(
            ColumnAsset(table_ref=T1, column_name="old_col", name="停用列"), status="disabled"
        ),
        AssetRecord(ColumnAsset(table_ref=T3, column_name="revenue", name="月报收入")),
        AssetRecord(
            ValueAnchorAsset(table_ref=T1, column_name="asset_type", raw_value="2", label="视频")
        ),
        AssetRecord(
            ValueAnchorAsset(table_ref=T1, column_name="asset_type", raw_value="9", label="废弃"),
            status="disabled",
        ),
        AssetRecord(
            ValueAnchorAsset(table_ref=T3, column_name="status", raw_value="1", label="ok")
        ),
        # Global join inside module A -> included
        AssetRecord(
            JoinAsset(
                scope=None,
                left_table_ref=T1,
                right_table_ref=T2,
                on=[JoinCondition(left_column="project_id", right_column="id")],
                cardinality="many_to_one",
            )
        ),
        # Module A scoped join inside module A -> included
        AssetRecord(
            JoinAsset(
                scope="mod_a",
                left_table_ref=T1,
                right_table_ref=T2,
                on=[JoinCondition(left_column="owner_id", right_column="id")],
                cardinality="many_to_one",
            )
        ),
        # Cross-module global join (T1 in A, T3 in B) -> excluded from A
        AssetRecord(
            JoinAsset(
                scope=None,
                left_table_ref=T1,
                right_table_ref=T3,
                on=[JoinCondition(left_column="project_id", right_column="project_id")],
                cardinality="many_to_one",
            )
        ),
        # Join scoped to module B even though both ends are in module A -> excluded from A
        AssetRecord(
            JoinAsset(
                scope="mod_b",
                left_table_ref=T1,
                right_table_ref=T2,
                on=[JoinCondition(left_column="alt_id", right_column="id")],
                cardinality="many_to_one",
            )
        ),
        # Disabled join inside module A -> excluded
        AssetRecord(
            JoinAsset(
                scope="mod_a",
                left_table_ref=T1,
                right_table_ref=T2,
                on=[JoinCondition(left_column="old_id", right_column="id")],
                cardinality="many_to_one",
            ),
            status="disabled",
        ),
        AssetRecord(
            SingleMetricAsset(
                domain_code="mod_a",
                code="ad_spend",
                name="消耗",
                additivity="additive",
                routes=[MetricRoute(table_ref=T1, expression="SUM(cost_micros) / 1000000.0")],
            )
        ),
        AssetRecord(
            CompositeMetricAsset(
                domain_code="mod_a",
                code="roas",
                name="ROAS",
                additivity="non_additive",
                depends_on_metrics=["ad_spend"],
                algorithm="收入除消耗",
                reference_sql="SELECT 1",
            )
        ),
        AssetRecord(
            SingleMetricAsset(
                domain_code="mod_a",
                code="legacy_metric",
                name="旧指标",
                additivity="additive",
                routes=[MetricRoute(table_ref=T1, expression="SUM(x)")],
            ),
            status="disabled",
        ),
        AssetRecord(
            SingleMetricAsset(
                domain_code="mod_b",
                code="other_metric",
                name="其他模块指标",
                additivity="additive",
                routes=[MetricRoute(table_ref=T3, expression="SUM(revenue)")],
            )
        ),
        AssetRecord(RuleAsset(domain_code="mod_a", code="r1", name="规则1", description="正文")),
        AssetRecord(
            RuleAsset(domain_code="mod_a", code="r_off", name="停用规则", description="正文"),
            status="disabled",
        ),
        AssetRecord(RuleAsset(domain_code="mod_b", code="r_b", name="B规则", description="正文")),
        AssetRecord(
            VerifiedQueryAsset(domain_code="mod_a", code="vq1", question="问题A", sql="SELECT 1")
        ),
        AssetRecord(
            VerifiedQueryAsset(domain_code="mod_a", code="vq_off", question="停用", sql="SELECT 0"),
            status="disabled",
        ),
        AssetRecord(
            VerifiedQueryAsset(domain_code="mod_b", code="vq_b", question="问题B", sql="SELECT 2")
        ),
    ]


def test_build_release_package_scopes_and_excludes_disabled() -> None:
    pkg = build_release_package("mod_a", _sample_records())

    assert pkg.format_version == PACKAGE_FORMAT_VERSION
    assert pkg.domain.code == "mod_a"
    assert [t.table_ref for t in pkg.tables] == [T1, T2]
    assert [c.column_name for c in pkg.columns] == ["cost_micros"]
    assert [a.raw_value for a in pkg.value_anchors] == ["2"]
    assert len(pkg.joins) == 2
    assert {j.scope for j in pkg.joins} == {None, "mod_a"}
    assert [m.code for m in pkg.metrics] == ["ad_spend", "roas"]
    assert [r.code for r in pkg.rules] == ["r1"]
    assert [q.code for q in pkg.verified_queries] == ["vq1"]


def test_build_release_package_is_deterministic_across_input_order() -> None:
    records = _sample_records()
    pkg_forward = build_release_package("mod_a", records)
    pkg_reversed = build_release_package("mod_a", list(reversed(records)))
    assert pkg_forward.model_dump_json() == pkg_reversed.model_dump_json()


def test_build_release_package_reports_missing_or_disabled_domain_and_tables() -> None:
    with pytest.raises(PublishError) as missing_domain:
        build_release_package("unknown", _sample_records())
    assert missing_domain.value.issues == ("missing domain: unknown",)

    disabled_domain_records = [
        AssetRecord(DomainAsset(code="mod_x", name="停用模块", table_refs=[T1]), status="disabled")
    ]
    with pytest.raises(PublishError) as disabled_domain:
        build_release_package("mod_x", disabled_domain_records)
    assert disabled_domain.value.issues == ("disabled domain: mod_x",)

    records_with_bad_tables = [
        AssetRecord(DomainAsset(code="mod_err", name="出错模块", table_refs=[T1, T2, T3])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="日表",
                category="business",
            )
        ),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.projects",
                name="项目表",
                category="dictionary",
            ),
            status="disabled",
        ),
    ]
    with pytest.raises(PublishError) as table_err:
        build_release_package("mod_err", records_with_bad_tables)
    assert table_err.value.issues == (f"disabled table: {T2}", f"missing table: {T3}")


def test_parse_release_package_ignores_unknown_legacy_fields() -> None:
    pkg = build_release_package("mod_a", _sample_records())
    raw = pkg.model_dump()
    raw["legacy_envelope_field"] = "v0"
    raw["domain"]["legacy_domain_field"] = True
    raw["metrics"][0]["legacy_metric_field"] = "old"
    raw["metrics"][0]["routes"][0]["legacy_route_field"] = 42
    raw["joins"][0]["on"][0]["legacy_cond_field"] = "eq"

    parsed = parse_release_package(raw)
    assert parsed.model_dump_json() == pkg.model_dump_json()


def test_build_release_package_enriches_physical_types_and_legacy_snapshot_compat() -> None:
    records = [
        AssetRecord(DomainAsset(code="mod_p", name="模块P", table_refs=[T1])),
        AssetRecord(
            TableAsset(
                datasource="doris_main",
                table_fqn="tianji_bi.ads_daily",
                name="日表",
                category="business",
            )
        ),
        AssetRecord(ColumnAsset(table_ref=T1, column_name="stat_date", name="统计日期")),
        AssetRecord(
            ColumnAsset(
                table_ref=T1,
                column_name="cost_micros",
                name="花费",
                data_type="DECIMAL(18,2)",
            )
        ),
    ]
    pkg = build_release_package(
        "mod_p",
        records,
        physical_types={
            (T1, "STAT_DATE"): "DATE",
            (T1, "cost_micros"): "BIGINT",
        },
    )
    types_by_col = {c.column_name: c.data_type for c in pkg.columns}
    # Missing data_type is enriched from physical_types; explicit data_type is preserved.
    assert types_by_col["stat_date"] == "DATE"
    assert types_by_col["cost_micros"] == "DECIMAL(18,2)"

    # Legacy snapshots without data_type key on columns deserialize cleanly as None.
    legacy_raw = pkg.model_dump()
    for raw_col in legacy_raw["columns"]:
        raw_col.pop("data_type", None)
    parsed_legacy = parse_release_package(legacy_raw)
    assert all(c.data_type is None for c in parsed_legacy.columns)
