"""Live Apache Doris 3.x integration tests for metadata sync and watermark probing."""

from __future__ import annotations

import os
from typing import Any

import pymysql
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.security import PasswordCipher, generate_fernet_key
from datapilot.data.adapters import (
    DatasourceConnectionConfig,
    DorisAdapter,
)
from datapilot.db.tables import semantic_assets
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    MetricRoute,
    SingleMetricAsset,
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


async def test_live_doris_readonly_preview_on_tianji_bi_tables(pg_engine: AsyncEngine) -> None:
    host, port, user, password, db = _doris_env()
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

    plan = await wh_store.sync_tables(
        "doris_live",
        tables=["ads_google_ads_realtime_daily", "mv_ads_material_performance"],
        dry_run=True,
    )
    assert len(plan.tables) == 2
    by_ref = {diff.table_ref: diff for diff in plan.tables}

    daily = by_ref[f"doris_live:{db}.ads_google_ads_realtime_daily"]
    assert daily.state_snapshot.key_model == "UNIQUE_KEY"
    assert daily.state_snapshot.suggested_grain is not None
    assert "stat_date" in daily.state_snapshot.suggested_grain
    col_names = {c.column_name: c.name for c in daily.draft_columns}
    # Duplicate db_comment on country_code and country_name must be disambiguated.
    assert col_names["country_code"] != col_names["country_name"]

    mat = by_ref[f"doris_live:{db}.mv_ads_material_performance"]
    assert mat.state_snapshot.key_model == "DUPLICATE_KEY"
    assert mat.state_snapshot.suggested_grain is None
    tag_col = next(c for c in mat.state_snapshot.columns_snapshot if c.column_name == "tag_ids")
    assert tag_col.data_type == "array"

    # Dry-run leaves PG untouched.
    assert await wh_store.get_table_state(daily.table_ref) is None


async def test_live_doris_ephemeral_table_sync_alter_and_watermark(
    pg_engine: AsyncEngine,
) -> None:
    host, port, user, password, db = _doris_env()
    ephemeral_table = "dp_it_sync_probe"
    t_ref = f"doris_live:{db}.{ephemeral_table}"

    _exec_doris(host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{ephemeral_table}`")
    _exec_doris(
        host,
        port,
        user,
        password,
        db,
        f"""
        CREATE TABLE `{db}`.`{ephemeral_table}` (
          `stat_date` DATE NOT NULL COMMENT "统计日期",
          `project_id` BIGINT NOT NULL COMMENT "项目ID",
          `cost_micros` BIGINT NOT NULL COMMENT "广告微美元花费",
          `legacy_col` VARCHAR(64) NULL COMMENT "旧字段"
        ) ENGINE=OLAP
        UNIQUE KEY(`stat_date`, `project_id`)
        COMMENT "集成测试临时分区表"
        PARTITION BY RANGE(`stat_date`) (
          PARTITION p20261225 VALUES [("2026-12-25"), ("2026-12-26")),
          PARTITION p20261226 VALUES [("2026-12-26"), ("2026-12-27")),
          PARTITION p20261227 VALUES [("2026-12-27"), ("2026-12-28"))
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
            f"INSERT INTO `{db}`.`{ephemeral_table}` VALUES "
            "('2026-12-25', 101, 5000000, 'a'), ('2026-12-26', 101, 8000000, 'b')",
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

        # 1. Sync ephemeral table into PG.
        plan1 = await wh_store.sync_tables(
            "doris_live", tables=[ephemeral_table], actor="it_runner"
        )
        assert len(plan1.created_tables) == 1
        assert plan1.created_tables[0].category == "business"
        assert plan1.created_tables[0].partition_column == "stat_date"
        assert plan1.created_tables[0].grain == "复合唯一键: stat_date, project_id"

        # 2. Human refines cost_micros and creates a domain + metric referencing legacy_col.
        await store.upsert_asset(
            AssetType.COLUMN,
            ColumnAsset(
                table_ref=t_ref,
                column_name="cost_micros",
                name="人工精修花费",
                conversion_hint="cost_micros / 1000000.0",
                unit="USD",
            ),
            actor="analyst",
        )
        await store.upsert_asset(
            AssetType.DOMAIN,
            DomainAsset(code="it_domain", name="集成测试模块", table_refs=[t_ref]),
            actor="analyst",
        )
        await store.upsert_asset(
            AssetType.METRIC,
            SingleMetricAsset(
                domain_code="it_domain",
                code="legacy_cnt",
                name="旧字段计数",
                unit="count",
                additivity="additive",
                routes=[
                    MetricRoute(
                        table_ref=t_ref,
                        expression="COUNT(legacy_col)",
                        dimensions=["legacy_col"],
                    )
                ],
            ),
            actor="analyst",
        )
        snap = await store.publish("it_domain", actor="analyst")
        assert snap.version == 1

        # 3. Probe watermark against live Doris (p20261227 is empty, so MAX is 2026-12-26).
        async with pg_engine.connect() as conn:
            audit_before = (
                await conn.execute(
                    select(semantic_assets.c.updated_at).where(
                        semantic_assets.c.asset_type == AssetType.TABLE.value,
                        semantic_assets.c.asset_key == t_ref,
                    )
                )
            ).scalar_one()

        wm_results = await wh_store.refresh_watermarks(domain_code="it_domain")
        assert len(wm_results) == 1
        assert wm_results[0].watermark_date == "2026-12-26"

        async with pg_engine.connect() as conn:
            audit_after = (
                await conn.execute(
                    select(semantic_assets.c.updated_at).where(
                        semantic_assets.c.asset_type == AssetType.TABLE.value,
                        semantic_assets.c.asset_key == t_ref,
                    )
                )
            ).scalar_one()
        assert audit_after == audit_before

        # 4. ALTER TABLE ADD/DROP COLUMN and re-sync.
        _exec_doris(
            host,
            port,
            user,
            password,
            db,
            f"ALTER TABLE `{db}`.`{ephemeral_table}` "
            "ADD COLUMN `impressions` BIGINT COMMENT '展示次数', "
            "DROP COLUMN `legacy_col`",
        )
        plan2 = await wh_store.sync_tables(
            "doris_live", tables=[ephemeral_table], actor="it_runner"
        )
        assert [c.column_name for c in plan2.created_columns] == ["impressions"]
        assert plan2.columns_to_disable == (f"{t_ref}|legacy_col",)

        cost_col = await store.get_asset(AssetType.COLUMN, f"{t_ref}|cost_micros")
        assert cost_col is not None and isinstance(cost_col.asset, ColumnAsset)
        assert cost_col.asset.name == "人工精修花费"

        lint = await store.lint_domain("it_domain")
        assert lint.has_errors is True
        assert any("legacy_col" in issue.message for issue in lint.errors)
    finally:
        _exec_doris(
            host, port, user, password, db, f"DROP TABLE IF EXISTS `{db}`.`{ephemeral_table}`"
        )


async def test_live_doris_blocks_external_federated_catalog() -> None:
    host, port, user, password, db = _doris_env()
    adapter = DorisAdapter(
        DatasourceConnectionConfig(
            engine="doris",
            host=host,
            port=port,
            database_name=db,
            username=user,
            password=password,
        )
    )
    with pytest.raises(ValueError, match="internal"):
        await adapter.inspect_tables(prefixes=["ads_"], catalog="mysql_catalog")
    with pytest.raises(ValueError, match="联邦"):
        await adapter.inspect_tables(database="mysql_catalog.tianji_bi", prefixes=["ads_"])
