"""Offline unit tests for pure metadata sync planning, fingerprinting, and watermarks."""

from __future__ import annotations

from datetime import date, datetime

from datapilot.data.adapters.base import PhysicalColumnInfo, PhysicalTableSchema
from datapilot.semantic.assets import AssetStatus, ColumnAsset, TableAsset
from datapilot.semantic.sync import (
    TableStateSnapshot,
    build_suggested_grain,
    compute_schema_fingerprint,
    format_watermark_value,
    plan_table_sync,
)


def test_fingerprint_grain_and_watermark_helpers() -> None:
    cols_a = [
        PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "花费"),
        PhysicalColumnInfo("stat_date", "date", "date", False, True, "日期"),
    ]
    cols_b = [
        PhysicalColumnInfo("STAT_DATE", "DATE", "date", False, True, "不同注释不影响指纹"),
        PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, ""),
    ]
    cols_changed = [
        PhysicalColumnInfo("stat_date", "date", "date", False, True, "日期"),
        PhysicalColumnInfo("cost_micros", "decimal", "decimal(18,2)", False, False, "花费"),
    ]
    assert compute_schema_fingerprint(cols_a) == compute_schema_fingerprint(cols_b)
    assert compute_schema_fingerprint(cols_a).startswith("sha256:")
    assert compute_schema_fingerprint(cols_a) != compute_schema_fingerprint(cols_changed)

    assert build_suggested_grain("UNIQUE_KEY", ["stat_date", "project_id"]) == (
        "复合唯一键: stat_date, project_id"
    )
    assert build_suggested_grain("AGGREGATE_KEY", ["dt", "country"]) == "聚合维度键: dt, country"
    assert build_suggested_grain("PRIMARY_KEY", ["dt", "acct_id"]) == "复合主键: dt, acct_id"
    assert build_suggested_grain("UNIQUE_KEY", ["project_id"]) is None
    assert build_suggested_grain("PRIMARY_KEY", ["id"]) is None
    assert build_suggested_grain("DUPLICATE_KEY", ["stat_date", "material_id"]) is None
    assert build_suggested_grain("NONE", []) is None

    assert format_watermark_value(date(2026, 12, 26)) == "2026-12-26"
    assert format_watermark_value(datetime(2026, 12, 26, 15, 30, 0)) == "2026-12-26"
    assert format_watermark_value(20261226) == "20261226"
    assert format_watermark_value("  2026-12-26 ") == "2026-12-26"
    assert format_watermark_value("   ") is None
    assert format_watermark_value(None) is None


def test_plan_table_sync_initial_draft_and_duplicate_comment_disambiguation() -> None:
    physical_tables = [
        PhysicalTableSchema(
            database_name="tianji_bi",
            table_name="ads_daily",
            comment="Google Ads 日表",
            columns=(
                PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
                PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目ID"),
                PhysicalColumnInfo(
                    "country_code", "varchar", "varchar(50)", False, False, "国家字典补充"
                ),
                PhysicalColumnInfo(
                    "country_name", "varchar", "varchar(255)", False, False, "国家字典补充"
                ),
                PhysicalColumnInfo("raw_status", "int", "int(11)", True, False, "status"),
                PhysicalColumnInfo("status", "int", "int(11)", True, False, ""),
                PhysicalColumnInfo("raw_flag", "int", "int(11)", True, False, ""),
            ),
            key_model="UNIQUE_KEY",
            key_columns=("stat_date", "project_id"),
            partition_column="stat_date",
        ),
        PhysicalTableSchema(
            database_name="tianji_bi",
            table_name="projects",
            comment="",
            columns=(
                PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目ID"),
            ),
            key_model="UNIQUE_KEY",
            key_columns=("project_id",),
            partition_column=None,
        ),
    ]

    plan = plan_table_sync(
        datasource_code="doris_main",
        database_name="tianji_bi",
        physical_tables=physical_tables,
        existing_states={},
        existing_tables={},
        existing_columns={},
    )
    assert len(plan.created_tables) == 2
    ads_diff, proj_diff = plan.tables

    assert ads_diff.draft_table is not None
    assert ads_diff.draft_table.category == "business"
    assert ads_diff.draft_table.partition_column == "stat_date"
    assert ads_diff.draft_table.grain == "复合唯一键: stat_date, project_id"
    assert ads_diff.draft_table.name == "Google Ads 日表"
    assert ads_diff.fingerprint_changed is True

    col_names = {c.column_name: c.name for c in ads_diff.draft_columns}
    col_types = {c.column_name: c.data_type for c in ads_diff.draft_columns}
    assert col_names["stat_date"] == "统计日期"
    assert col_types["stat_date"] == "date"
    assert col_types["project_id"] == "bigint"
    assert col_types["country_code"] == "varchar"
    assert col_names["country_code"] == "国家字典补充 (country_code)"
    assert col_names["country_name"] == "国家字典补充 (country_name)"
    assert col_names["raw_status"] == "status (raw_status)"
    assert col_names["status"] == "status"
    assert col_names["raw_flag"] == "raw_flag"

    assert proj_diff.draft_table is not None
    assert proj_diff.draft_table.category == "dictionary"
    assert proj_diff.draft_table.partition_column is None
    assert proj_diff.draft_table.grain is None
    assert proj_diff.draft_table.name == "projects"


def test_plan_table_sync_resync_preserves_human_edits_and_disables_dropped_columns() -> None:
    t_ref = "doris_main:tianji_bi.ads_daily"
    prev_cols = (
        PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
        PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "微美元花费"),
        PhysicalColumnInfo("old_cost", "bigint", "bigint(20)", False, False, "旧花费"),
        PhysicalColumnInfo("etl_batch_id", "varchar", "varchar(30)", False, False, "批次"),
    )
    prev_state = TableStateSnapshot(
        table_ref=t_ref,
        schema_fingerprint=compute_schema_fingerprint(prev_cols),
        columns_snapshot=prev_cols,
        key_model="UNIQUE_KEY",
        suggested_grain=None,
        watermark_date="2026-12-26",
    )

    live_cols = (
        PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
        PhysicalColumnInfo("cost_micros", "decimal", "decimal(18,2)", False, False, "微美元花费"),
        PhysicalColumnInfo("etl_batch_id", "varchar", "varchar(30)", False, False, "批次"),
        PhysicalColumnInfo("impressions", "bigint", "bigint(20)", False, False, "展示次数"),
    )
    existing_table = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="人工精修表名",
        category="business",
        partition_column="stat_date",
    )
    existing_cols: dict[str, tuple[ColumnAsset, AssetStatus]] = {
        "stat_date": (
            ColumnAsset(table_ref=t_ref, column_name="stat_date", name="统计日期"),
            "active",
        ),
        "cost_micros": (
            ColumnAsset(
                table_ref=t_ref,
                column_name="cost_micros",
                name="广告消耗原料",
                conversion_hint="cost_micros / 1000000.0",
                unit="USD",
            ),
            "active",
        ),
        "old_cost": (
            ColumnAsset(table_ref=t_ref, column_name="old_cost", name="旧花费"),
            "active",
        ),
        "etl_batch_id": (
            ColumnAsset(table_ref=t_ref, column_name="etl_batch_id", name="批次号"),
            "disabled",
        ),
    }

    plan = plan_table_sync(
        datasource_code="doris_main",
        database_name="tianji_bi",
        physical_tables=[
            PhysicalTableSchema(
                database_name="tianji_bi",
                table_name="ads_daily",
                comment="Google Ads 日表",
                columns=live_cols,
                key_model="UNIQUE_KEY",
                key_columns=("stat_date",),
                partition_column="stat_date",
            )
        ],
        existing_states={t_ref: prev_state},
        existing_tables={t_ref: (existing_table, "active")},
        existing_columns={t_ref: existing_cols},
    )

    diff = plan.tables[0]
    assert diff.draft_table is None
    assert [c.column_name for c in diff.draft_columns] == ["impressions"]
    assert diff.preserved_column_count == 3
    assert diff.columns_to_disable == (f"{t_ref}|old_cost",)
    assert diff.added_physical_columns == ("impressions",)
    assert diff.dropped_physical_columns == ("old_cost",)
    assert len(diff.type_changed_columns) == 1
    assert diff.type_changed_columns[0].column_name == "cost_micros"
    assert diff.state_snapshot.watermark_date == "2026-12-26"


def test_plan_table_sync_skips_logical_view_columns() -> None:
    t_ref = "doris_main:tianji_bi.ads_unified"
    view_table = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_unified",
        name="冷热联合视图",
        category="business",
        view_sql="SELECT * FROM tianji_bi.ads_hot UNION ALL SELECT * FROM tianji_bi.ads_cold",
    )
    existing_cols: dict[str, tuple[ColumnAsset, AssetStatus]] = {
        "virtual_col": (
            ColumnAsset(table_ref=t_ref, column_name="virtual_col", name="虚拟列"),
            "active",
        )
    }
    plan = plan_table_sync(
        datasource_code="doris_main",
        database_name="tianji_bi",
        physical_tables=[
            PhysicalTableSchema(
                database_name="tianji_bi",
                table_name="ads_unified",
                comment="",
                columns=(PhysicalColumnInfo("stat_date", "date", "date", False, False, ""),),
                key_model="NONE",
                key_columns=(),
                partition_column=None,
            )
        ],
        existing_states={},
        existing_tables={t_ref: (view_table, "active")},
        existing_columns={t_ref: existing_cols},
    )
    diff = plan.tables[0]
    assert diff.draft_table is None
    assert diff.draft_columns == ()
    assert diff.columns_to_disable == ()
