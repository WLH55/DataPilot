"""PostgreSQL integration-backed unit tests for SemanticAssetStore."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from datapilot.core.errors import NotFoundError
from datapilot.db.tables import (
    semantic_active_releases,
    semantic_assets,
    semantic_domain_releases,
)
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
    VerifiedQueryAsset,
    compute_asset_key,
)
from datapilot.semantic.errors import PublishError
from datapilot.semantic.release import AssetRecord
from datapilot.semantic.store import SemanticAssetStore

T_ADS = "doris_main:tianji_bi.ads_daily"
T_PROJ = "doris_main:tianji_bi.projects"
T_OTHER = "mysql_bi:tianji_bi.monthly_summary"


async def _seed_realtime_module(store: SemanticAssetStore, actor: str = "alice") -> None:
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时看板", table_refs=[T_ADS, T_PROJ]),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_daily",
            name="日表",
            category="business",
            partition_column="stat_date",
        ),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.projects",
            name="项目表",
            category="dictionary",
        ),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="cost_micros", name="花费微美元"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.VALUE_ANCHOR,
        ValueAnchorAsset(table_ref=T_ADS, column_name="asset_type", raw_value="2", label="视频"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.JOIN,
        JoinAsset(
            scope=None,
            left_table_ref=T_ADS,
            right_table_ref=T_PROJ,
            on=[JoinCondition(left_column="project_id", right_column="id")],
            cardinality="many_to_one",
            note="全局关联项目表",
        ),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="花费",
            additivity="additive",
            routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros) / 1000000.0")],
        ),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.RULE,
        RuleAsset(domain_code="realtime", code="organic", name="自然量", description="自然流量"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.VERIFIED_QUERY,
        VerifiedQueryAsset(
            domain_code="realtime",
            code="daily_spend",
            question="昨天花费多少",
            sql="SELECT SUM(cost_micros) / 1000000.0 FROM tianji_bi.ads_daily",
        ),
        actor=actor,
    )


async def test_edit_area_upsert_identity_and_out_of_order_writes(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)

    # Out-of-order writes: save column and domain before tables exist.
    col = await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="cost_micros", name="原始名"),
        actor="alice",
    )
    assert col.updated_by == "alice"
    assert col.status == "active"

    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时看板", table_refs=[T_ADS]),
        actor="alice",
    )

    # Updating Chinese name keeps the same record.
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="花费",
            additivity="additive",
            routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros)")],
        ),
        actor="alice",
    )
    updated = await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告消耗",
            additivity="additive",
            routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros) / 1000000.0")],
        ),
        actor="bob",
    )
    metrics = await store.list_assets(AssetType.METRIC, domain_code="realtime")
    assert len(metrics) == 1
    assert metrics[0].asset.name == "广告消耗"  # type: ignore[union-attr]
    assert updated.updated_by == "bob"


async def test_join_storage_symmetry_listing_and_composite_identity(
    pg_engine: AsyncEngine,
) -> None:
    store = SemanticAssetStore(pg_engine)

    # Different join columns -> two distinct edges.
    j_create = await store.upsert_asset(
        AssetType.JOIN,
        JoinAsset(
            scope=None,
            left_table_ref=T_ADS,
            right_table_ref=T_PROJ,
            on=[JoinCondition(left_column="created_project_id", right_column="id")],
            cardinality="many_to_one",
            note="按创建关联",
        ),
        actor="alice",
    )
    j_settle = await store.upsert_asset(
        AssetType.JOIN,
        JoinAsset(
            scope="realtime",
            left_table_ref=T_ADS,
            right_table_ref=T_PROJ,
            on=[JoinCondition(left_column="settled_project_id", right_column="id")],
            cardinality="many_to_one",
            note="按结算关联",
        ),
        actor="alice",
    )
    assert j_create.table_ref is None
    assert j_settle.table_ref is None
    assert j_create.asset_key != j_settle.asset_key

    # Reversed composite columns update the same join row while keeping latest input order.
    j_comp_1 = await store.upsert_asset(
        AssetType.JOIN,
        JoinAsset(
            scope="realtime",
            left_table_ref=T_ADS,
            right_table_ref=T_PROJ,
            on=[
                JoinCondition(left_column="a", right_column="x"),
                JoinCondition(left_column="b", right_column="y"),
            ],
            cardinality="one_to_one",
        ),
        actor="alice",
    )
    j_comp_2 = await store.upsert_asset(
        AssetType.JOIN,
        JoinAsset(
            scope="realtime",
            left_table_ref=T_ADS,
            right_table_ref=T_PROJ,
            on=[
                JoinCondition(left_column="b", right_column="y"),
                JoinCondition(left_column="a", right_column="x"),
            ],
            cardinality="one_to_one",
            note="已更新",
        ),
        actor="bob",
    )
    assert j_comp_1.id == j_comp_2.id
    assert isinstance(j_comp_2.asset, JoinAsset)
    assert [c.left_column for c in j_comp_2.asset.on] == ["b", "a"]

    # Listing by table_ref hits BOTH left and right tables.
    by_left = await store.list_assets(AssetType.JOIN, table_ref=T_ADS)
    by_right = await store.list_assets(AssetType.JOIN, table_ref=T_PROJ)
    by_other = await store.list_assets(AssetType.JOIN, table_ref=T_OTHER)
    assert len(by_left) == 3
    assert {item.asset_key for item in by_left} == {item.asset_key for item in by_right}
    assert by_other == []

    # Listing by domain_code excludes global (scope=None) joins.
    by_domain = await store.list_assets(AssetType.JOIN, domain_code="realtime")
    assert len(by_domain) == 2
    assert all(item.domain_code == "realtime" for item in by_domain)


async def test_disable_idempotency_missing_error_and_re_enable(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    rule = RuleAsset(domain_code="realtime", code="organic", name="自然量", description="说明")
    key = compute_asset_key(rule)

    with pytest.raises(NotFoundError):
        await store.disable_asset(AssetType.RULE, key, actor="alice")
    with pytest.raises(NotFoundError):
        await store.enable_asset(AssetType.RULE, key, actor="alice")

    await store.upsert_asset(AssetType.RULE, rule, actor="alice")
    disabled_1 = await store.disable_asset(AssetType.RULE, key, actor="bob")
    assert disabled_1.status == "disabled"
    assert disabled_1.updated_by == "bob"

    # Re-disabling is idempotent.
    disabled_2 = await store.disable_asset(AssetType.RULE, key, actor="carol")
    assert disabled_2.status == "disabled"
    assert disabled_2.updated_by == "carol"

    assert await store.list_assets(AssetType.RULE, domain_code="realtime") == []
    with_disabled = await store.list_assets(
        AssetType.RULE, domain_code="realtime", include_disabled=True
    )
    assert len(with_disabled) == 1

    # Editing a disabled asset updates content without reactivating it.
    edited = await store.upsert_asset(
        AssetType.RULE,
        rule.model_copy(update={"description": "补充备注"}),
        actor="dave",
    )
    assert edited.status == "disabled"
    assert edited.updated_by == "dave"
    assert edited.asset.description == "补充备注"  # type: ignore[union-attr]
    assert await store.list_assets(AssetType.RULE, domain_code="realtime") == []

    # Explicit enable_asset restores active status and is idempotent.
    restored = await store.enable_asset(AssetType.RULE, key, actor="eve")
    assert restored.status == "active"
    assert restored.updated_by == "eve"
    assert len(await store.list_assets(AssetType.RULE, domain_code="realtime")) == 1

    enabled_again = await store.enable_asset(AssetType.RULE, key, actor="frank")
    assert enabled_again.status == "active"
    assert enabled_again.updated_by == "frank"


async def test_publish_isolation_versioning_and_rollback(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    assert await store.get_active_release("realtime") is None
    assert await store.list_releases("realtime") == []

    await _seed_realtime_module(store, actor="alice")
    v1 = await store.publish("realtime", actor="alice")
    assert v1.version == 1
    assert v1.published_by == "alice"
    assert len(v1.package.rules) == 1

    active = await store.get_active_release("realtime")
    assert active is not None
    assert active.release_id == v1.release_id
    assert active.version == 1

    # Editing and disabling in edit area does NOT affect live v1 snapshot.
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="ad_spend",
            name="广告消耗v2",
            additivity="additive",
            routes=[MetricRoute(table_ref=T_ADS, expression="SUM(cost_micros) / 1000.0")],
        ),
        actor="bob",
    )
    await store.disable_asset(AssetType.RULE, "realtime|organic", actor="bob")
    still_v1 = await store.get_active_release("realtime")
    assert still_v1 is not None
    assert still_v1.package.metrics[0].name == "花费"
    assert len(still_v1.package.rules) == 1

    # Publish v2 -> v1 snapshot remains immutable.
    v2 = await store.publish("realtime", actor="bob")
    assert v2.version == 2
    assert v2.published_by == "bob"
    assert v2.package.metrics[0].name == "广告消耗v2"
    assert v2.package.rules == []

    fetched_v1 = await store.get_release("realtime", 1)
    assert fetched_v1 is not None
    assert fetched_v1.package.model_dump_json() == v1.package.model_dump_json()

    # Publish v3 then roll back to v2.
    v3 = await store.publish("realtime", actor="carol")
    assert v3.version == 3

    rolled = await store.rollback("realtime", 2, actor="dave")
    assert rolled.release_id == v2.release_id
    assert rolled.version == 2
    assert await store.get_release("realtime", 3) is not None

    history = await store.list_releases("realtime")
    assert [(h.version, h.published_by, h.is_active) for h in history] == [
        (3, "carol", False),
        (2, "bob", True),
        (1, "alice", False),
    ]

    async with pg_engine.connect() as conn:
        pointer_actor = await conn.scalar(
            select(semantic_active_releases.c.updated_by).where(
                semantic_active_releases.c.domain_code == "realtime"
            )
        )
    assert pointer_actor == "dave"

    # Rollback to non-existent version raises NotFoundError and keeps pointer on v2.
    with pytest.raises(NotFoundError):
        await store.rollback("realtime", 99, actor="dave")
    after_bad_rb = await store.get_active_release("realtime")
    assert after_bad_rb is not None
    assert after_bad_rb.version == 2


async def test_publish_failure_leaves_no_partial_state(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="broken", name="缺表模块", table_refs=[T_ADS, T_OTHER]),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_daily",
            name="日表",
            category="business",
        ),
        actor="alice",
    )

    with pytest.raises(PublishError) as exc_info:
        await store.publish("broken", actor="alice")
    assert exc_info.value.issues == (f"missing table: {T_OTHER}",)

    await store.disable_asset(AssetType.DOMAIN, "broken", actor="alice")
    with pytest.raises(PublishError) as disabled_exc:
        await store.publish("broken", actor="alice")
    assert disabled_exc.value.issues == ("disabled domain: broken",)

    async with pg_engine.connect() as conn:
        snap_count = await conn.scalar(select(func.count()).select_from(semantic_domain_releases))
        ptr_count = await conn.scalar(select(func.count()).select_from(semantic_active_releases))
    assert snap_count == 0
    assert ptr_count == 0


async def test_concurrent_publish_only_one_succeeds(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")

    barrier = asyncio.Barrier(2)
    orig_load = store._load_domain_records

    async def synchronized_load(conn: AsyncConnection, domain_code: str) -> list[AssetRecord]:
        records = await orig_load(conn, domain_code)
        await barrier.wait()
        return records

    monkeypatch.setattr(store, "_load_domain_records", synchronized_load)

    results = await asyncio.gather(
        store.publish("realtime", actor="alice"),
        store.publish("realtime", actor="bob"),
        return_exceptions=True,
    )
    successes = [r for r in results if not isinstance(r, BaseException)]
    conflicts = [r for r in results if isinstance(r, PublishError)]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert "并发发布冲突" in str(conflicts[0])

    history = await store.list_releases("realtime")
    assert len(history) == 1
    assert history[0].version == 1
    assert history[0].is_active is True


async def test_get_release_ignores_legacy_unknown_fields_in_db(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    v1 = await store.publish("realtime", actor="alice")

    # Simulate legacy snapshot containing removed fields at package & nested levels.
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                """
                UPDATE semantic_domain_releases
                SET package = jsonb_set(
                    jsonb_set(
                        jsonb_set(package, '{legacy_root}', '"old"'::jsonb),
                        '{metrics,0,routes,0,legacy_priority}',
                        '5'::jsonb
                    ),
                    '{joins,0,on,0,legacy_op}',
                    '"="'::jsonb
                )
                WHERE id = :rid
                """
            ),
            {"rid": v1.release_id},
        )

    reloaded = await store.get_release("realtime", 1)
    assert reloaded is not None
    assert reloaded.package.model_dump_json() == v1.package.model_dump_json()


async def test_db_constraints_block_cross_domain_pointer_and_bad_status(
    pg_engine: AsyncEngine,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    v1 = await store.publish("realtime", actor="alice")

    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO semantic_active_releases (domain_code, release_id, updated_by) "
                    "VALUES ('other_domain', :rid, 'mallory')"
                ),
                {"rid": v1.release_id},
            )

    with pytest.raises(IntegrityError):
        async with pg_engine.begin() as conn:
            await conn.execute(
                text("UPDATE semantic_assets SET status = 'archived' WHERE asset_key = 'realtime'")
            )


async def test_publish_repeatable_read_prevents_torn_snapshot(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")

    orig_load = store._load_domain_records
    edit_done = False

    async def load_with_mid_publish_edit(
        conn: AsyncConnection, domain_code: str
    ) -> list[AssetRecord]:
        nonlocal edit_done
        if not edit_done:
            edit_done = True
            # Establish the REPEATABLE READ snapshot first, then commit a concurrent edit
            # on a separate connection before reading module assets.
            await conn.scalar(text("SELECT 1"))
            await store.upsert_asset(
                AssetType.RULE,
                RuleAsset(
                    domain_code="realtime",
                    code="late_rule",
                    name="途中新增规则",
                    description="不应进入本次发布快照",
                ),
                actor="bob",
            )
        return await orig_load(conn, domain_code)

    monkeypatch.setattr(store, "_load_domain_records", load_with_mid_publish_edit)
    v1 = await store.publish("realtime", actor="alice")
    assert [r.code for r in v1.package.rules] == ["organic"]


async def test_publish_vs_rollback_conflict_leaves_no_partial_snapshot(
    pg_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    v1 = await store.publish("realtime", actor="alice")
    await store.publish("realtime", actor="alice")

    orig_load = store._load_domain_records
    triggered = False

    async def load_with_concurrent_rollback(
        conn: AsyncConnection, domain_code: str
    ) -> list[AssetRecord]:
        nonlocal triggered
        records = await orig_load(conn, domain_code)
        if not triggered:
            triggered = True
            await store.rollback(domain_code, v1.version, actor="bob")
        return records

    monkeypatch.setattr(store, "_load_domain_records", load_with_concurrent_rollback)
    with pytest.raises(PublishError, match="并发发布冲突"):
        await store.publish("realtime", actor="alice")

    history = await store.list_releases("realtime")
    assert [(h.version, h.is_active) for h in history] == [(2, False), (1, True)]


async def test_table_count_sanity_in_semantic_assets(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    async with pg_engine.connect() as conn:
        total = await conn.scalar(select(func.count()).select_from(semantic_assets))
        null_join_refs = await conn.scalar(
            select(func.count())
            .select_from(semantic_assets)
            .where(
                semantic_assets.c.asset_type == AssetType.JOIN.value,
                semantic_assets.c.table_ref.is_not(None),
            )
        )
    assert total == 9
    assert null_join_refs == 0


def test_store_rejects_blank_actor() -> None:
    # Ensure validation happens cleanly without needing a live connection.
    from datapilot.semantic.store import _require_actor

    with pytest.raises(ValueError, match="actor"):
        _require_actor("   ")
    assert _require_actor(" alice ") == "alice"
