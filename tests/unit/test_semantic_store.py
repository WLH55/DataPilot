"""PostgreSQL integration-backed unit tests for SemanticAssetStore."""

from __future__ import annotations

import asyncio
from pathlib import Path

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
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="stat_date", name="统计日期"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="asset_type", name="素材类型"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="project_id", name="项目ID"),
        actor=actor,
    )
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_PROJ, column_name="id", name="项目主键"),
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
    assert total == 13
    assert null_join_refs == 0


async def test_publish_blocks_lint_errors_and_allows_warnings(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")

    # Seed module lacks unit on ad_spend -> warning only, lint_domain ok, publish succeeds.
    report = await store.lint_domain("realtime")
    assert report.ok
    assert any(w.code == "missing_metric_unit" for w in report.warnings)
    v1 = await store.publish("realtime", actor="alice")
    assert v1.version == 1

    # Add a privacy column bound to a value_anchor -> error blocks publish & keeps v1 pointer.
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_ADS, column_name="phone", name="手机号", privacy="pii"),
        actor="bob",
    )
    await store.upsert_asset(
        AssetType.VALUE_ANCHOR,
        ValueAnchorAsset(table_ref=T_ADS, column_name="phone", raw_value="1", label="测试"),
        actor="bob",
    )
    with pytest.raises(PublishError, match="静态体检未通过") as exc_info:
        await store.publish("realtime", actor="bob")
    assert any("privacy" in msg or "隐私" in msg for msg in exc_info.value.issues)

    active = await store.get_active_release("realtime")
    assert active is not None
    assert active.version == 1
    assert len(await store.list_releases("realtime")) == 1


async def test_analyze_impact_against_postgres(pg_engine: AsyncEngine) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    await store.upsert_asset(
        AssetType.METRIC,
        CompositeMetricAsset(
            domain_code="realtime",
            code="roas",
            name="ROAS",
            unit="ratio",
            additivity="non_additive",
            depends_on_metrics=["ad_spend"],
            algorithm="rev / ad_spend",
            reference_sql="SELECT 1",
        ),
        actor="alice",
    )

    # Seed an unrelated table and column to ensure scoped impact queries never leak them.
    await store.upsert_asset(
        AssetType.TABLE,
        TableAsset(
            datasource="mysql_bi",
            table_fqn="tianji_bi.monthly_summary",
            name="无关月表",
            category="business",
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.COLUMN,
        ColumnAsset(table_ref=T_OTHER, column_name="cost_micros", name="月表无关花费"),
        actor="alice",
    )

    report = await store.analyze_impact(AssetType.TABLE, T_ADS)
    keys = {(i.asset_type, i.asset_key): i.direct for i in report.items}
    assert keys[(AssetType.DOMAIN, "realtime")] is True
    assert keys[(AssetType.METRIC, "realtime|ad_spend")] is True
    assert keys[(AssetType.METRIC, "realtime|roas")] is False
    assert keys[(AssetType.VERIFIED_QUERY, "realtime|daily_spend")] is True
    assert (AssetType.COLUMN, f"{T_OTHER}|cost_micros") not in keys

    # Column impact (metric expression + transitive composite; join key).
    cost_col_report = await store.analyze_impact(AssetType.COLUMN, f"{T_ADS}|cost_micros")
    cost_keys = {(i.asset_type, i.asset_key): i.direct for i in cost_col_report.items}
    assert cost_keys[(AssetType.METRIC, "realtime|ad_spend")] is True
    assert cost_keys[(AssetType.METRIC, "realtime|roas")] is False
    assert (AssetType.COLUMN, f"{T_OTHER}|cost_micros") not in cost_keys

    proj_col_report = await store.analyze_impact(AssetType.COLUMN, f"{T_ADS}|project_id")
    assert any(i.asset_type is AssetType.JOIN and i.direct for i in proj_col_report.items)

    # Metric impact (same-domain composite only).
    metric_report = await store.analyze_impact(AssetType.METRIC, "realtime|ad_spend")
    assert [(i.asset_key, i.direct) for i in metric_report.items] == [("realtime|roas", True)]

    # Leaf asset type returns empty items without error.
    rule_report = await store.analyze_impact(AssetType.RULE, "realtime|organic")
    assert rule_report.items == ()

    # disable_asset is NOT blocked by downstream references.
    await store.disable_asset(AssetType.TABLE, T_ADS, actor="bob")
    disabled_report = await store.analyze_impact(AssetType.TABLE, T_ADS)
    assert disabled_report.target_key == T_ADS

    with pytest.raises(NotFoundError):
        await store.analyze_impact(AssetType.TABLE, "doris_main:missing.tbl")


async def test_yaml_import_dry_run_atomic_and_export_round_trip(
    pg_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")
    await store.disable_asset(AssetType.RULE, "realtime|organic", actor="alice")

    before_keep = await store.get_asset(AssetType.METRIC, "realtime|ad_spend")
    assert before_keep is not None

    patch_yaml = tmp_path / "patch.yaml"
    patch_yaml.write_text(
        """
metrics:
  - domain_code: realtime
    code: ad_spend
    name: 花费
    additivity: additive
    kind: single
    routes:
      - table_ref: doris_main:tianji_bi.ads_daily
        expression: SUM(cost_micros) / 1000000.0
  - domain_code: realtime
    code: clicks
    name: 点击数
    unit: count
    additivity: additive
    kind: single
    routes:
      - table_ref: doris_main:tianji_bi.ads_daily
        expression: COUNT(1)
rules:
  - domain_code: realtime
    code: organic
    name: 自然量
    description: 补充备注
""",
        encoding="utf-8",
    )

    dry_plan = await store.import_yaml(patch_yaml, dry_run=True)
    assert [i.asset_key for i in dry_plan.created] == ["realtime|clicks"]
    assert [(u.item.asset_key, u.changed_fields) for u in dry_plan.updated] == [
        ("realtime|organic", ("description",))
    ]
    assert [i.asset_key for i in dry_plan.unchanged] == ["realtime|ad_spend"]
    assert [i.asset_key for i in dry_plan.disabled_warnings] == ["realtime|organic"]
    assert await store.get_asset(AssetType.METRIC, "realtime|clicks") is None

    applied = await store.import_yaml(patch_yaml, actor="carol", dry_run=False)
    assert [i.asset_key for i in applied.created] == ["realtime|clicks"]

    # Unchanged record keeps original actor & updated_at untouched.
    after_keep = await store.get_asset(AssetType.METRIC, "realtime|ad_spend")
    assert after_keep is not None
    assert after_keep.updated_by == before_keep.updated_by
    assert after_keep.updated_at == before_keep.updated_at

    # Disabled rule edited without status stays disabled.
    organic = await store.get_asset(AssetType.RULE, "realtime|organic")
    assert organic is not None
    assert organic.status == "disabled"
    assert organic.asset.description == "补充备注"  # type: ignore[union-attr]

    # Export active-only and include_disabled, verify round-trip yields zero changes.
    exported_active = await store.export_domain_yaml("realtime")
    assert "organic" not in exported_active
    export_path = tmp_path / "realtime_export.yaml"
    export_path.write_text(exported_active, encoding="utf-8")
    round_trip = await store.import_yaml(export_path, dry_run=True)
    assert round_trip.created == ()
    assert round_trip.updated == ()
    assert round_trip.status_changes == ()
    assert len(round_trip.unchanged) > 0

    exported_all = await store.export_domain_yaml("realtime", include_disabled=True)
    assert "status: disabled" in exported_all

    # Explicit status: active reactivates the rule.
    reactivate = tmp_path / "reactivate.yaml"
    reactivate.write_text(
        """
rules:
  - domain_code: realtime
    code: organic
    name: 自然量
    description: 补充备注
    status: active
""",
        encoding="utf-8",
    )
    react_plan = await store.import_yaml(reactivate, actor="dave", dry_run=False)
    assert [(s.item.asset_key, s.old_status, s.new_status) for s in react_plan.status_changes] == [
        ("realtime|organic", "disabled", "active")
    ]

    # Atomic rollback: trigger real DB failure on the second INSERT inside the same transaction.
    fail_yaml = tmp_path / "fail.yaml"
    fail_yaml.write_text(
        """
rules:
  - domain_code: realtime
    code: rollback_r1
    name: 回滚1
    description: desc
  - domain_code: realtime
    code: rollback_r2
    name: 回滚2
    description: desc
""",
        encoding="utf-8",
    )
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE OR REPLACE FUNCTION _test_fail_r2() RETURNS trigger AS $$
                BEGIN
                    IF NEW.asset_key = 'realtime|rollback_r2' THEN
                        RAISE EXCEPTION 'simulated crash mid-import';
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                """
            )
        )
        await conn.execute(
            text(
                """
                CREATE TRIGGER _trg_test_fail_r2
                BEFORE INSERT ON semantic_assets
                FOR EACH ROW EXECUTE FUNCTION _test_fail_r2();
                """
            )
        )
    try:
        with pytest.raises(Exception, match="simulated crash"):
            await store.import_yaml(fail_yaml, actor="eve", dry_run=False)
    finally:
        async with pg_engine.begin() as conn:
            await conn.execute(text("DROP TRIGGER IF EXISTS _trg_test_fail_r2 ON semantic_assets"))
            await conn.execute(text("DROP FUNCTION IF EXISTS _test_fail_r2()"))

    assert await store.get_asset(AssetType.RULE, "realtime|rollback_r1") is None
    assert await store.get_asset(AssetType.RULE, "realtime|rollback_r2") is None

    with pytest.raises(NotFoundError):
        await store.export_domain_yaml("nonexistent")

    # Disabled domain with default export yields empty YAML rather than orphan tables/metrics.
    await store.disable_asset(AssetType.DOMAIN, "realtime", actor="eve")
    disabled_export = await store.export_domain_yaml("realtime")
    assert disabled_export.strip() == "{}"


def test_store_rejects_blank_actor() -> None:
    # Ensure validation happens cleanly without needing a live connection.
    from datapilot.semantic.store import _require_actor

    with pytest.raises(ValueError, match="actor"):
        _require_actor("   ")
    assert _require_actor(" alice ") == "alice"


async def test_publish_enriches_column_data_type_from_warehouse_table_states(
    pg_engine: AsyncEngine,
) -> None:
    from datapilot.data.adapters import PhysicalColumnInfo
    from datapilot.db.tables import warehouse_table_states

    store = SemanticAssetStore(pg_engine)
    await _seed_realtime_module(store, actor="alice")

    # Seed warehouse_table_states with physical column types for T_ADS.
    async with pg_engine.begin() as conn:
        await conn.execute(
            warehouse_table_states.insert().values(
                table_ref=T_ADS,
                schema_fingerprint="sha256:test",
                columns_snapshot=[
                    PhysicalColumnInfo(
                        column_name="stat_date",
                        data_type="DATE",
                        raw_type="date",
                        is_nullable=False,
                        is_key=True,
                    ).to_dict(),
                    PhysicalColumnInfo(
                        column_name="cost_micros",
                        data_type="BIGINT",
                        raw_type="bigint(20)",
                        is_nullable=False,
                        is_key=False,
                    ).to_dict(),
                    PhysicalColumnInfo(
                        column_name="project_id",
                        data_type="BIGINT",
                        raw_type="bigint(20)",
                        is_nullable=False,
                        is_key=True,
                    ).to_dict(),
                ],
            )
        )

    snap = await store.publish("realtime", actor="alice")
    types_by_col = {(c.table_ref, c.column_name): c.data_type for c in snap.package.columns}
    assert types_by_col[(T_ADS, "stat_date")] == "DATE"
    assert types_by_col[(T_ADS, "cost_micros")] == "BIGINT"
    assert types_by_col[(T_ADS, "project_id")] == "BIGINT"
    # Column absent from warehouse_table_states stays None without failing publish.
    assert types_by_col[(T_ADS, "asset_type")] is None
    assert types_by_col[(T_PROJ, "id")] is None
