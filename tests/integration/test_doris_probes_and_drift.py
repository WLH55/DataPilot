"""Live Apache Doris 3.x integration tests for JOIN probes, smoke preview, and schema drift."""

from __future__ import annotations

import os
from decimal import Decimal
from typing import Any

import pymysql
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.security import PasswordCipher, generate_fernet_key
from datapilot.semantic.assets import (
    AssetType,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    compute_asset_key,
)
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import DatasourceInput, WarehouseSyncStore

pytestmark = pytest.mark.integration


def _doris_env() -> tuple[str, int, str, str, str]:
    host = os.environ.get("DATAPILOT_TEST_DORIS_HOST", "").strip()
    if not host:
        pytest.skip("DATAPILOT_TEST_DORIS_HOST is not set; skipping live Doris integration tests")
    port = int(os.environ.get("DATAPILOT_TEST_DORIS_PORT", "19030"))
    user = os.environ.get("DATAPILOT_TEST_DORIS_USER", "root")
    password = os.environ.get("DATAPILOT_TEST_DORIS_PASSWORD", "")
    db = os.environ.get("DATAPILOT_TEST_DORIS_DB", "tianji_bi")
    return host, port, user, password, db


def _exec_doris(host: str, port: int, user: str, password: str, db: str, sql: str) -> None:
    conn: Any = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=db,
        autocommit=True,
        charset="utf8mb4",
    )
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
    finally:
        conn.close()


async def test_live_doris_join_uniqueness_composite_and_1d_date_range_fanout(
    pg_engine: AsyncEngine,
) -> None:
    host, port, user, password, db = _doris_env()
    ads_tbl = "dp_it_join_ads"
    cfg_tbl = "dp_it_join_cfg"
    ads_ref = f"doris_live:{db}.{ads_tbl}"
    cfg_ref = f"doris_live:{db}.{cfg_tbl}"

    for tbl in (ads_tbl, cfg_tbl):
        _exec_doris(host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{tbl}`")

    _exec_doris(
        host,
        port,
        user,
        password,
        db,
        f"""
        CREATE TABLE `{db}`.`{ads_tbl}` (
          `stat_date` DATE NOT NULL,
          `project_id` BIGINT NOT NULL,
          `cost_micros` BIGINT NOT NULL
        ) ENGINE=OLAP
        UNIQUE KEY(`stat_date`, `project_id`)
        PARTITION BY RANGE(`stat_date`) (
          PARTITION p20261225 VALUES [("2026-12-25"), ("2026-12-26")),
          PARTITION p20261226 VALUES [("2026-12-26"), ("2026-12-27"))
        )
        DISTRIBUTED BY HASH(`project_id`) BUCKETS 1
        PROPERTIES ("replication_allocation" = "tag.location.default: 1")
        """,
    )
    _exec_doris(
        host,
        port,
        user,
        password,
        db,
        f"""
        CREATE TABLE `{db}`.`{cfg_tbl}` (
          `project_id` BIGINT NOT NULL,
          `start_date` DATE NOT NULL,
          `end_date` DATE NOT NULL,
          `target_roi` DECIMAL(10, 2) NOT NULL
        ) ENGINE=OLAP
        DUPLICATE KEY(`project_id`, `start_date`)
        DISTRIBUTED BY HASH(`project_id`) BUCKETS 1
        PROPERTIES ("replication_allocation" = "tag.location.default: 1")
        """,
    )
    try:
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"INSERT INTO `{db}`.`{ads_tbl}` VALUES "
            "('2026-12-25', 101, 2000000), "
            "('2026-12-26', 101, 3000000), "
            "('2026-12-26', 102, 4000000)",
        )
        # project_id=101 has 2 non-overlapping periods; project_id=102 has 1 period.
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"INSERT INTO `{db}`.`{cfg_tbl}` VALUES "
            "(101, '2026-11-01', '2026-11-30', 1.20), "
            "(101, '2026-12-01', '2026-12-31', 1.50), "
            "(102, '2026-12-01', '2026-12-31', 1.80)",
        )

        store = SemanticAssetStore(pg_engine)
        wh_store = WarehouseSyncStore(pg_engine, cipher=PasswordCipher([generate_fernet_key()]))
        await wh_store.upsert_datasource(
            DatasourceInput(
                code="doris_live",
                name="本地 Doris 实库",
                engine="doris",
                host=host,
                port=port,
                database_name=db,
                username=user,
                password=password,
            ),
            actor="it_runner",
        )
        await wh_store.sync_tables("doris_live", tables=[ads_tbl, cfg_tbl], actor="it_runner")

        # 1) Plain join on project_id catches duplicate project_id=101 in right table.
        j_plain = JoinAsset(
            left_table_ref=ads_ref,
            right_table_ref=cfg_ref,
            on=[JoinCondition(left_column="project_id", right_column="project_id")],
            cardinality="many_to_one",
        )
        await store.upsert_asset(AssetType.JOIN, j_plain, actor="it_runner")
        res_dup = await wh_store.probe_join(compute_asset_key(j_plain))
        assert res_dup.probe_mode == "right_uniqueness"
        assert res_dup.right_key_unique is False
        assert res_dup.fanout_detected is True
        assert res_dup.matches_declared is False
        assert res_dup.duplicate_samples[0].key_values == {"project_id": 101}
        assert res_dup.duplicate_samples[0].duplicate_count == 2

        # 2) Composite key (project_id, start_date) exercises CONCAT_WS(UNHEX('1F'), ...) on Doris.
        j_comp = JoinAsset(
            scope="comp_test",
            left_table_ref=ads_ref,
            right_table_ref=cfg_ref,
            on=[
                JoinCondition(left_column="project_id", right_column="project_id"),
                JoinCondition(left_column="stat_date", right_column="start_date"),
            ],
            cardinality="many_to_one",
        )
        await store.upsert_asset(AssetType.JOIN, j_comp, actor="it_runner")
        res_comp = await wh_store.probe_join(compute_asset_key(j_comp))
        assert res_comp.right_key_unique is True
        assert res_comp.matches_declared is True

        # 3) Date-range cross-table extra_condition runs real 1-day LEFT JOIN on 2026-12-26.
        j_range = JoinAsset(
            scope="range_test",
            left_table_ref=ads_ref,
            right_table_ref=cfg_ref,
            on=[JoinCondition(left_column="project_id", right_column="project_id")],
            extra_condition="l.stat_date BETWEEN r.start_date AND r.end_date",
            cardinality="many_to_one",
        )
        await store.upsert_asset(AssetType.JOIN, j_range, actor="it_runner")
        res_range_ok = await wh_store.probe_join(compute_asset_key(j_range))
        assert res_range_ok.probe_mode == "left_join_1d"
        assert res_range_ok.partition_date == "2026-12-26"
        assert res_range_ok.left_total_rows == 2
        assert res_range_ok.joined_rows == 2
        assert res_range_ok.fanout_detected is False
        assert res_range_ok.matches_declared is True

        # 4) Insert an overlapping date period -> 1-day LEFT JOIN catches real fan-out (2 -> 3)!
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"INSERT INTO `{db}`.`{cfg_tbl}` VALUES (101, '2026-12-15', '2026-12-31', 1.60)",
        )
        res_range_bad = await wh_store.probe_join(compute_asset_key(j_range))
        assert res_range_bad.left_total_rows == 2
        assert res_range_bad.joined_rows == 3
        assert res_range_bad.fanout_detected is True
        assert res_range_bad.matches_declared is False
    finally:
        for tbl in (ads_tbl, cfg_tbl):
            _exec_doris(host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{tbl}`")


async def test_live_doris_smoke_preview_and_drop_column_drift_lifecycle(
    pg_engine: AsyncEngine,
) -> None:
    host, port, user, password, db = _doris_env()
    tbl_name = "dp_it_drift_ads"
    t_ref = f"doris_live:{db}.{tbl_name}"

    _exec_doris(host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{tbl_name}`")
    _exec_doris(
        host,
        port,
        user,
        password,
        db,
        f"""
        CREATE TABLE `{db}`.`{tbl_name}` (
          `stat_date` DATE NOT NULL COMMENT "统计日期",
          `project_id` BIGINT NOT NULL COMMENT "项目ID",
          `cost_micros` BIGINT NOT NULL COMMENT "微美元花费",
          `clicks` BIGINT NOT NULL COMMENT "点击数",
          `revenue` DECIMAL(18, 2) NOT NULL COMMENT "收入"
        ) ENGINE=OLAP
        UNIQUE KEY(`stat_date`, `project_id`)
        PARTITION BY RANGE(`stat_date`) (
          PARTITION p20261225 VALUES [("2026-12-25"), ("2026-12-26")),
          PARTITION p20261226 VALUES [("2026-12-26"), ("2026-12-27"))
        )
        DISTRIBUTED BY HASH(`project_id`) BUCKETS 1
        PROPERTIES (
          "replication_allocation" = "tag.location.default: 1",
          "light_schema_change" = "true"
        )
        """,
    )
    try:
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"INSERT INTO `{db}`.`{tbl_name}` VALUES "
            "('2026-12-25', 101, 1000000, 10, 5.00), "
            "('2026-12-26', 101, 2000000, 50, 12.00), "
            "('2026-12-26', 102, 3000000, 70, 18.00)",
        )

        store = SemanticAssetStore(pg_engine)
        wh_store = WarehouseSyncStore(pg_engine, cipher=PasswordCipher([generate_fernet_key()]))
        await wh_store.upsert_datasource(
            DatasourceInput(
                code="doris_live",
                name="本地 Doris 实库",
                engine="doris",
                host=host,
                port=port,
                database_name=db,
                username=user,
                password=password,
            ),
            actor="it_runner",
        )
        await wh_store.sync_tables("doris_live", tables=[tbl_name], actor="it_runner")

        await store.upsert_asset(
            AssetType.DOMAIN,
            DomainAsset(code="it_probe", name="实库探针模块", table_refs=[t_ref]),
            actor="it_runner",
        )
        ad_spend = SingleMetricAsset(
            domain_code="it_probe",
            code="ad_spend",
            name="广告花费",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=t_ref, expression="SUM(cost_micros) / 1000000.0")],
        )
        clicks_cnt = SingleMetricAsset(
            domain_code="it_probe",
            code="clicks_cnt",
            name="点击数",
            additivity="additive",
            routes=[MetricRoute(table_ref=t_ref, expression="SUM(clicks)")],
        )
        roas = CompositeMetricAsset(
            domain_code="it_probe",
            code="roas",
            name="广告ROAS",
            additivity="non_additive",
            depends_on_tables=[t_ref],
            depends_on_metrics=["ad_spend"],
            algorithm="收入除以花费",
            reference_sql=(
                f"SELECT SUM(revenue) / NULLIF(SUM(cost_micros) / 1000000.0, 0) "
                f"FROM `{db}`.`{tbl_name}`"
            ),
        )
        for m in (ad_spend, clicks_cnt, roas):
            await store.upsert_asset(AssetType.METRIC, m, actor="it_runner")

        # 1) First-publish smoke preview calculates real 1-day values on 2026-12-26.
        smoke1 = await wh_store.smoke_preview_domain("it_probe")
        assert smoke1.compared_against_version is None
        by_code1 = {item.metric_code: item for item in smoke1.items}
        assert by_code1["ad_spend"].status == "ok"
        assert Decimal(str(by_code1["ad_spend"].value)) == Decimal("5")
        assert by_code1["ad_spend"].row_count == 2
        assert by_code1["ad_spend"].partition_date == "2026-12-26"
        assert by_code1["clicks_cnt"].status == "ok"
        assert by_code1["clicks_cnt"].value == 120
        assert by_code1["roas"].status == "skipped"

        v1 = await store.publish("it_probe", actor="it_runner")
        assert v1.version == 1

        # 2) Modify ONLY ad_spend formula (simulate /10000 typo) -> smoke only runs ad_spend!
        await store.upsert_asset(
            AssetType.METRIC,
            ad_spend.model_copy(
                update={
                    "routes": [
                        MetricRoute(table_ref=t_ref, expression="SUM(cost_micros) / 10000.0")
                    ]
                }
            ),
            actor="it_runner",
        )
        smoke2 = await wh_store.smoke_preview_domain("it_probe")
        assert smoke2.compared_against_version == 1
        assert smoke2.skipped_unchanged_count == 2
        assert len(smoke2.items) == 1
        assert smoke2.items[0].metric_code == "ad_spend"
        assert Decimal(str(smoke2.items[0].value)) == Decimal("500")

        # 3) Real Doris ALTER TABLE DROP COLUMN cost_micros -> 1054 recheck & patrol isolate!
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"ALTER TABLE `{db}`.`{tbl_name}` DROP COLUMN `cost_micros`",
        )
        recheck = await wh_store.recheck_table_on_error(
            t_ref, error_code=1054, error_message="Unknown column 'cost_micros'"
        )
        assert recheck.checked_tables == 1
        issues = await wh_store.list_drift_issues(domain_code="it_probe")
        assert {(i.asset_type, i.asset_key, i.column_name) for i in issues} == {
            (AssetType.METRIC, "it_probe|ad_spend", "cost_micros"),
            (AssetType.METRIC, "it_probe|roas", "cost_micros"),
        }

        # Repeat patrol creates zero duplicate rows.
        await wh_store.patrol_schema_drift(table_refs=[t_ref])
        assert len(await wh_store.list_drift_issues(domain_code="it_probe")) == 2

        # 4) Admin updates formulas to stop using cost_micros and publishes v2 -> auto-resolved!
        await store.disable_asset(AssetType.COLUMN, f"{t_ref}|cost_micros", actor="it_runner")
        await store.upsert_asset(
            AssetType.METRIC,
            ad_spend.model_copy(
                update={"routes": [MetricRoute(table_ref=t_ref, expression="SUM(revenue)")]}
            ),
            actor="it_runner",
        )
        await store.upsert_asset(
            AssetType.METRIC,
            roas.model_copy(
                update={
                    "reference_sql": (
                        f"SELECT SUM(revenue) / NULLIF(SUM(clicks), 0) FROM `{db}`.`{tbl_name}`"
                    )
                }
            ),
            actor="it_runner",
        )
        v2 = await store.publish("it_probe", actor="it_runner")
        assert v2.version == 2
        assert await wh_store.list_drift_issues(domain_code="it_probe") == []
        hist = await wh_store.list_drift_issues(domain_code="it_probe", include_resolved=True)
        assert len(hist) == 2
        assert all(i.status == "resolved" and i.resolved_at is not None for i in hist)
    finally:
        _exec_doris(host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{tbl_name}`")
