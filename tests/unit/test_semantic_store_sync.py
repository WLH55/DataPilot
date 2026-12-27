"""PostgreSQL integration tests for encrypted datasources, atomic sync, and watermarks."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.errors import ConfigurationError, DataPilotError, NotFoundError
from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key
from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.db.tables import semantic_assets, warehouse_datasources
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
)
from datapilot.semantic.errors import PublishError
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import DatasourceInput, WarehouseSyncStore


class _StubAdapter(WarehouseAdapter):
    engine_type = "doris"

    def __init__(
        self,
        config: DatasourceConnectionConfig,
        *,
        schemas: Sequence[PhysicalTableSchema],
        max_values: dict[str, Any],
    ) -> None:
        super().__init__(config)
        self._schemas = list(schemas)
        self._max_values = dict(max_values)
        self.received_password = config.password

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        return None

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        return database or self._config.database_name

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
        return CostCheckResult(passed=True)

    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        matched: list[PhysicalTableSchema] = []
        for item in self._schemas:
            if item.database_name != database:
                continue
            if all_tables and not tables and not prefixes:
                matched.append(item)
            elif tables and item.table_name in tables:
                matched.append(item)
            elif prefixes and any(item.table_name.startswith(p) for p in prefixes):
                matched.append(item)
        return matched

    async def probe_max_value(
        self,
        *,
        partition_column: str,
        database: str | None = None,
        table_name: str | None = None,
        view_sql: str | None = None,
        catalog: str | None = None,
    ) -> Any:
        key = "__view__" if view_sql is not None else f"{database}.{table_name}"
        return self._max_values.get(key)


async def test_datasource_crud_encryption_status_and_key_rotation(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SECRET_KEYS_ENV, raising=False)
    store_no_key = WarehouseSyncStore(pg_engine)
    ds_payload = DatasourceInput(
        code="doris_main",
        name="天玑 Doris 主仓",
        engine="doris",
        host="10.0.12.8",
        port=9030,
        database_name="tianji_bi",
        username="dp_ro",
        password="plain-secret-password",
    )
    with pytest.raises(ConfigurationError):
        await store_no_key.upsert_datasource(ds_payload, actor="admin")

    key1 = generate_fernet_key()
    key2 = generate_fernet_key()
    cipher1 = PasswordCipher([key1])
    store = WarehouseSyncStore(pg_engine, cipher=cipher1)

    saved = await store.upsert_datasource(ds_payload, actor="admin")
    assert saved.code == "doris_main"
    assert saved.status == "active"
    assert not hasattr(saved, "password")
    assert not hasattr(saved, "encrypted_password")

    async with pg_engine.connect() as conn:
        raw_enc = (
            await conn.execute(
                select(warehouse_datasources.c.encrypted_password).where(
                    warehouse_datasources.c.code == "doris_main"
                )
            )
        ).scalar_one()
    assert raw_enc != "plain-secret-password"
    assert cipher1.decrypt(raw_enc) == "plain-secret-password"

    # Disable, update host -> must remain disabled until explicitly enabled.
    disabled = await store.disable_datasource("doris_main", actor="admin")
    assert disabled.status == "disabled"
    assert await store.list_datasources(include_disabled=False) == []
    assert len(await store.list_datasources(include_disabled=True)) == 1

    updated = await store.upsert_datasource(
        ds_payload.model_copy(update={"host": "10.0.12.9"}),
        actor="admin2",
    )
    assert updated.host == "10.0.12.9"
    assert updated.status == "disabled"

    # Multi-key rotation decrypts old row seamlessly.
    rotated_store = WarehouseSyncStore(pg_engine, cipher=PasswordCipher([key2, key1]))
    enabled = await rotated_store.enable_datasource("doris_main", actor="admin2")
    assert enabled.status == "active"
    fetched = await rotated_store.get_datasource("doris_main")
    assert fetched is not None and fetched.host == "10.0.12.9"

    with pytest.raises(NotFoundError):
        await rotated_store.disable_datasource("missing_ds", actor="admin")


async def test_sync_preview_commit_resync_drop_column_blocks_publish_and_rollback(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    t_ref = "doris_main:tianji_bi.ads_daily"

    v1_schema = PhysicalTableSchema(
        database_name="tianji_bi",
        table_name="ads_daily",
        comment="Google Ads 日表",
        columns=(
            PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
            PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目ID"),
            PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "微美元花费"),
            PhysicalColumnInfo("old_cost", "bigint", "bigint(20)", False, False, "旧花费"),
            PhysicalColumnInfo("etl_batch_id", "varchar", "varchar(30)", False, False, "批次号"),
        ),
        key_model="UNIQUE_KEY",
        key_columns=("stat_date", "project_id"),
        partition_column="stat_date",
    )
    live_schemas: list[PhysicalTableSchema] = [v1_schema]
    max_values: dict[str, Any] = {"tianji_bi.ads_daily": date(2026, 12, 26)}

    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _StubAdapter(cfg, schemas=live_schemas, max_values=max_values),
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris 主仓",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="root",
            password="secret-pw",
        ),
        actor="admin",
    )

    # Missing filter rejected.
    with pytest.raises(ValueError, match="all_tables"):
        await wh_store.sync_tables("doris_main", dry_run=True)

    # Dry-run writes zero rows.
    preview = await wh_store.sync_tables("doris_main", prefixes=["ads_"], dry_run=True)
    assert len(preview.created_tables) == 1
    assert len(preview.created_columns) == 5
    assert await wh_store.get_table_state(t_ref) is None
    assert await store.get_asset(AssetType.TABLE, t_ref) is None

    # Commit initial sync.
    committed = await wh_store.sync_tables("doris_main", prefixes=["ads_"], actor="sync_bot")
    assert len(committed.created_tables) == 1
    state = await wh_store.get_table_state(t_ref)
    assert state is not None
    assert state.key_model == "UNIQUE_KEY"
    assert state.suggested_grain == "复合唯一键: stat_date, project_id"
    assert len(await wh_store.list_table_states(table_refs=[t_ref])) == 1

    # Human edits cost_micros, disables noise column etl_batch_id, and wires a module + metric.
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(
            table_ref=t_ref,
            column_name="cost_micros",
            name="广告消耗原料",
            synonyms=["花费"],
            conversion_hint="cost_micros / 1000000.0",
            unit="USD",
        ),
        actor="analyst",
    )
    await store.disable_asset(AssetType.COLUMN, f"{t_ref}|etl_batch_id", actor="analyst")
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时看板", table_refs=[t_ref]),
        actor="analyst",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="legacy_spend",
            name="旧口径花费",
            unit="USD",
            additivity="additive",
            routes=[
                MetricRoute(
                    table_ref=t_ref,
                    expression="SUM(old_cost)",
                    dimensions=["old_cost"],
                )
            ],
        ),
        actor="analyst",
    )
    snap_v1 = await store.publish("realtime", actor="analyst")
    assert snap_v1.version == 1

    # Warehouse adds impressions and drops old_cost.
    live_schemas[0] = PhysicalTableSchema(
        database_name="tianji_bi",
        table_name="ads_daily",
        comment="Google Ads 日表",
        columns=(
            PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
            PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目ID"),
            PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "微美元花费"),
            PhysicalColumnInfo("etl_batch_id", "varchar", "varchar(30)", False, False, "批次号"),
            PhysicalColumnInfo("impressions", "bigint", "bigint(20)", False, False, "展示次数"),
        ),
        key_model="UNIQUE_KEY",
        key_columns=("stat_date", "project_id"),
        partition_column="stat_date",
    )

    resync = await wh_store.sync_tables("doris_main", tables=["ads_daily"], actor="sync_bot")
    assert [c.column_name for c in resync.created_columns] == ["impressions"]
    assert resync.columns_to_disable == (f"{t_ref}|old_cost",)

    # Verify human edits preserved, etl_batch_id stays disabled, old_cost disabled (not deleted).
    cost_stored = await store.get_asset(AssetType.COLUMN, f"{t_ref}|cost_micros")
    assert cost_stored is not None
    assert isinstance(cost_stored.asset, ColumnAsset)
    assert cost_stored.asset.name == "广告消耗原料"
    assert cost_stored.asset.conversion_hint == "cost_micros / 1000000.0"

    etl_stored = await store.get_asset(AssetType.COLUMN, f"{t_ref}|etl_batch_id")
    assert etl_stored is not None and etl_stored.status == "disabled"

    old_cost_stored = await store.get_asset(AssetType.COLUMN, f"{t_ref}|old_cost")
    assert old_cost_stored is not None and old_cost_stored.status == "disabled"
    assert isinstance(old_cost_stored.asset, ColumnAsset)
    assert old_cost_stored.asset.name == "旧花费"

    # Existing linter / publish automatically rejects the metric referencing disabled old_cost!
    with pytest.raises(PublishError) as pub_exc:
        await store.publish("realtime", actor="analyst")
    assert any("old_cost" in issue for issue in pub_exc.value.issues)

    # Verify mid-sync atomic rollback via real PG trigger.
    live_schemas.append(
        PhysicalTableSchema(
            database_name="tianji_bi",
            table_name="ads_rollback_test",
            comment="回滚表",
            columns=(PhysicalColumnInfo("dt", "date", "date", False, True, "日期"),),
            key_model="NONE",
            key_columns=(),
            partition_column="dt",
        )
    )
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION fail_rollback_col() RETURNS trigger AS $$
                BEGIN
                    IF NEW.asset_key = 'doris_main:tianji_bi.ads_rollback_test|dt' THEN
                        RAISE EXCEPTION 'forced_sync_rollback';
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                CREATE TRIGGER trg_fail_rollback_col
                BEFORE INSERT ON semantic_assets
                FOR EACH ROW EXECUTE FUNCTION fail_rollback_col();
                """
            )
        )
    try:
        with pytest.raises(Exception, match="forced_sync_rollback"):
            await wh_store.sync_tables("doris_main", tables=["ads_rollback_test"], actor="sync_bot")
        assert await wh_store.get_table_state("doris_main:tianji_bi.ads_rollback_test") is None
        assert (
            await store.get_asset(AssetType.TABLE, "doris_main:tianji_bi.ads_rollback_test") is None
        )
    finally:
        async with pg_engine.begin() as conn:
            await conn.execute(
                text(
                    "DROP TRIGGER IF EXISTS trg_fail_rollback_col ON semantic_assets; "
                    "DROP FUNCTION IF EXISTS fail_rollback_col();"
                )
            )


async def test_refresh_watermarks_updates_state_only_and_skips_unpartitioned(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    max_values: dict[str, Any] = {
        "tianji_bi.ads_daily": date(2026, 12, 26),
        "tianji_bi.ads_empty": None,
        "__view__": "2026-12-27",
    }
    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _StubAdapter(cfg, schemas=[], max_values=max_values),
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="root",
        ),
        actor="admin",
    )

    refs = [
        "doris_main:tianji_bi.ads_daily",
        "doris_main:tianji_bi.projects",
        "doris_main:tianji_bi.ads_empty",
        "doris_main:tianji_bi.ads_view",
    ]
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_daily",
            name="日表",
            category="business",
            partition_column="stat_date",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.projects",
            name="项目字典",
            category="dictionary",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_empty",
            name="空日表",
            category="business",
            partition_column="stat_date",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_view",
            name="冷热逻辑视图",
            category="business",
            partition_column="stat_date",
            view_sql="SELECT stat_date FROM tianji_bi.ads_daily",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时看板", table_refs=refs),
        actor="alice",
    )

    async with pg_engine.connect() as conn:
        before_audit = (
            await conn.execute(
                select(semantic_assets.c.updated_by, semantic_assets.c.updated_at).where(
                    semantic_assets.c.asset_type == AssetType.TABLE.value,
                    semantic_assets.c.asset_key == "doris_main:tianji_bi.ads_daily",
                )
            )
        ).one()

    results = await wh_store.refresh_watermarks(domain_code="realtime")
    by_ref = {r.table_ref: r for r in results}
    assert by_ref["doris_main:tianji_bi.ads_daily"].watermark_date == "2026-12-26"
    assert by_ref["doris_main:tianji_bi.projects"].skipped is True
    assert by_ref["doris_main:tianji_bi.ads_empty"].watermark_date is None
    assert by_ref["doris_main:tianji_bi.ads_empty"].skipped is False
    assert by_ref["doris_main:tianji_bi.ads_view"].watermark_date == "2026-12-27"

    state_daily = await wh_store.get_table_state("doris_main:tianji_bi.ads_daily")
    assert state_daily is not None
    assert state_daily.watermark_date == "2026-12-26"
    assert state_daily.watermark_checked_at is not None
    assert await wh_store.get_table_state("doris_main:tianji_bi.projects") is None

    # semantic_assets audit columns must remain untouched!
    async with pg_engine.connect() as conn:
        after_audit = (
            await conn.execute(
                select(semantic_assets.c.updated_by, semantic_assets.c.updated_at).where(
                    semantic_assets.c.asset_type == AssetType.TABLE.value,
                    semantic_assets.c.asset_key == "doris_main:tianji_bi.ads_daily",
                )
            )
        ).one()
    assert after_audit == before_audit

    # Disabled datasource fails cleanly on watermark/sync.
    await wh_store.disable_datasource("doris_main", actor="admin")
    with pytest.raises(DataPilotError, match="已停用"):
        await wh_store.refresh_watermarks(table_refs=["doris_main:tianji_bi.ads_daily"])
