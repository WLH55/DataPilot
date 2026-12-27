"""PostgreSQL-backed unit tests for live probes, smoke preview, and 3-in-1 schema drift."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.core.security import PasswordCipher, generate_fernet_key
from datapilot.data.adapters import (
    CostCheckConfig,
    CostCheckResult,
    DatasourceConnectionConfig,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.semantic.assets import (
    AssetType,
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
    VerifiedQueryAsset,
    compute_asset_key,
)
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import DatasourceInput, WarehouseSyncStore


class _MutableStubAdapter(WarehouseAdapter):
    """Configurable offline stub adapter simulating Doris/MySQL queries & schema changes."""

    def __init__(
        self,
        config: DatasourceConnectionConfig,
        *,
        schemas_provider: Callable[[], list[PhysicalTableSchema]],
        query_handler: Callable[[str, Sequence[Any] | None], list[dict[str, Any]]] | None = None,
        max_values: dict[str, Any] | None = None,
        call_log: list[str] | None = None,
    ) -> None:
        self.engine_type = config.engine
        super().__init__(config)
        self._schemas_provider = schemas_provider
        self._query_handler = query_handler
        self._max_values = max_values or {}
        self._call_log = call_log if call_log is not None else []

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
        self._call_log.append(f"inspect:{database}:{','.join(tables or prefixes or ('*',))}")
        out: list[PhysicalTableSchema] = []
        for schema in self._schemas_provider():
            if schema.database_name != database:
                continue
            if tables and schema.table_name not in tables:
                continue
            if prefixes and not any(schema.table_name.startswith(p) for p in prefixes):
                continue
            out.append(schema)
        return out

    async def probe_max_value(
        self,
        *,
        partition_column: str,
        database: str | None = None,
        table_name: str | None = None,
        view_sql: str | None = None,
        catalog: str | None = None,
    ) -> Any:
        self._call_log.append(f"max:{table_name or 'view'}:{partition_column}")
        return self._max_values.get(table_name or "view")

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        self._call_log.append(f"sql:{sql}")
        if self._query_handler is None:
            return []
        return self._query_handler(sql, params)[:max_rows]

    async def fetch_table_column_signatures(
        self,
        *,
        table_names: Sequence[str],
        database: str | None = None,
        catalog: str | None = None,
    ) -> dict[str, tuple[tuple[str, str, str], ...]]:
        self._call_log.append(f"sigs:{database}:{','.join(table_names)}")
        target_db = database or self._config.database_name
        wanted = set(table_names)
        sigs: dict[str, tuple[tuple[str, str, str], ...]] = {}
        for schema in self._schemas_provider():
            if schema.database_name == target_db and schema.table_name in wanted:
                sigs[schema.table_name] = tuple(
                    (c.column_name, c.data_type.casefold(), (c.raw_type or c.data_type).casefold())
                    for c in schema.columns
                )
        return sigs


def _make_ads_schema(
    *,
    clicks_type: tuple[str, str] = ("int", "int(11)"),
    include_cost: bool = True,
    country_type: tuple[str, str] = ("varchar", "varchar(50)"),
) -> PhysicalTableSchema:
    cols = [
        PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
        PhysicalColumnInfo("project_id", "bigint", "bigint(20)", False, True, "项目ID"),
        PhysicalColumnInfo("clicks", clicks_type[0], clicks_type[1], False, False, "点击数"),
        PhysicalColumnInfo("revenue", "decimal", "decimal(18,2)", False, False, "收入"),
        PhysicalColumnInfo("country_name", country_type[0], country_type[1], True, False, "国家名"),
    ]
    if include_cost:
        cols.insert(
            2, PhysicalColumnInfo("cost_micros", "bigint", "bigint(20)", False, False, "微美元花费")
        )
    return PhysicalTableSchema(
        database_name="tianji_bi",
        table_name="ads_daily",
        comment="广告日表",
        columns=tuple(cols),
        key_model="UNIQUE_KEY",
        key_columns=("stat_date", "project_id"),
        partition_column="stat_date",
    )


async def test_probe_join_uniqueness_duplicates_1d_fanout_one_to_one_and_cross_source(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    calls: list[str] = []
    mode_state = {"dup_right": False, "fanout": False, "dup_left": False}

    def query_handler(sql: str, params: Sequence[Any] | None) -> list[dict[str, Any]]:
        if "HAVING COUNT(*) > 1" in sql:
            return [{"project_id": 101, "dup_cnt": 3}, {"project_id": 202, "dup_cnt": 2}]
        if "AS joined_rows" in sql:
            return [{"joined_rows": 140 if mode_state["fanout"] else 100}]
        if "AS left_rows" in sql:
            return [{"left_rows": 100}]
        if "AS distinct_keys" in sql:
            if "`ads_daily`" in sql:
                distinct = 50 if mode_state["dup_left"] else 100
                return [{"total_rows": 100, "null_key_rows": 0, "distinct_keys": distinct}]
            distinct = 8 if mode_state["dup_right"] else 10
            return [{"total_rows": 10, "null_key_rows": 0, "distinct_keys": distinct}]
        return []

    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _MutableStubAdapter(
            cfg,
            schemas_provider=lambda: [],
            query_handler=query_handler,
            max_values={"ads_daily": "2026-12-26"},
            call_log=calls,
        ),
    )

    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris主仓",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="dp_ro",
        ),
        actor="alice",
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="mysql_cfg",
            name="MySQL配置库",
            engine="mysql",
            host="10.0.0.2",
            port=3306,
            database_name="cfg_db",
            username="dp_ro",
        ),
        actor="alice",
    )

    ads = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    projects = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.projects",
        name="项目表",
        category="dictionary",
    )
    mysql_roi = TableAsset(
        datasource="mysql_cfg",
        table_fqn="cfg_db.target_roi",
        name="跨源ROI配置",
        category="dictionary",
    )
    for tbl in (ads, projects, mysql_roi):
        await store.upsert_asset(AssetType.TABLE, tbl, actor="alice")

    # 1) Normal many_to_one: clean right key -> no left table scan.
    j_plain = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=projects.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        cardinality="many_to_one",
    )
    await store.upsert_asset(AssetType.JOIN, j_plain, actor="alice")
    res_ok = await wh_store.probe_join(compute_asset_key(j_plain))
    assert res_ok.probe_mode == "right_uniqueness"
    assert res_ok.right_key_unique is True
    assert res_ok.matches_declared is True
    assert not any("ads_daily" in entry for entry in calls)

    # 2) Duplicate right key -> flags conflict & returns duplicate samples.
    mode_state["dup_right"] = True
    res_dup = await wh_store.probe_join(compute_asset_key(j_plain))
    assert res_dup.right_key_unique is False
    assert res_dup.fanout_detected is True
    assert res_dup.matches_declared is False
    assert [s.key_values for s in res_dup.duplicate_samples] == [
        {"project_id": 101},
        {"project_id": 202},
    ]

    # 3) one_to_one with clean right key & duplicate left key -> detects left violation.
    mode_state["dup_right"] = False
    mode_state["dup_left"] = True
    j_1to1 = j_plain.model_copy(update={"scope": "realtime", "cardinality": "one_to_one"})
    await store.upsert_asset(AssetType.JOIN, j_1to1, actor="alice")
    res_1to1 = await wh_store.probe_join(compute_asset_key(j_1to1))
    assert res_1to1.probe_mode == "both_uniqueness"
    assert res_1to1.right_key_unique is True
    assert res_1to1.left_key_unique is False
    assert res_1to1.matches_declared is False

    # 4) Same-source cross-table extra_condition -> 1-day LEFT JOIN probe (clean vs fanout).
    j_range = j_plain.model_copy(
        update={
            "scope": "range_check",
            "extra_condition": "l.stat_date BETWEEN r.start_date AND r.end_date",
        }
    )
    await store.upsert_asset(AssetType.JOIN, j_range, actor="alice")
    res_1d_ok = await wh_store.probe_join(compute_asset_key(j_range))
    assert res_1d_ok.probe_mode == "left_join_1d"
    assert res_1d_ok.partition_date == "2026-12-26"
    assert res_1d_ok.fanout_detected is False
    assert res_1d_ok.matches_declared is True

    mode_state["fanout"] = True
    res_1d_bad = await wh_store.probe_join(compute_asset_key(j_range))
    assert res_1d_bad.fanout_detected is True
    assert res_1d_bad.matches_declared is False

    # 5) Cross-datasource cross-table extra_condition -> falls back with DuckDB note.
    j_cross = JoinAsset(
        left_table_ref=ads.table_ref,
        right_table_ref=mysql_roi.table_ref,
        on=[JoinCondition(left_column="project_id", right_column="project_id")],
        extra_condition="l.stat_date BETWEEN r.start_date AND r.end_date",
        cardinality="many_to_one",
    )
    await store.upsert_asset(AssetType.JOIN, j_cross, actor="alice")
    res_cross = await wh_store.probe_join(compute_asset_key(j_cross))
    assert res_cross.probe_mode == "right_uniqueness"
    assert "DuckDB" in res_cross.message


async def test_smoke_preview_only_probes_changed_metrics_and_isolates_errors(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    calls: list[str] = []

    def query_handler(sql: str, params: Sequence[Any] | None) -> list[dict[str, Any]]:
        if "boom_col" in sql:
            raise RuntimeError("Unknown column 'boom_col'")
        if "cost_micros" in sql:
            return [{"metric_value": 12345.67, "row_count": 42}]
        return [{"metric_value": 999, "row_count": 42}]

    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _MutableStubAdapter(
            cfg,
            schemas_provider=lambda: [],
            query_handler=query_handler,
            max_values={"ads_daily": "2026-12-26", "empty_ads": None},
            call_log=calls,
        ),
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris主仓",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="dp_ro",
        ),
        actor="alice",
    )

    ads = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.ads_daily",
        name="广告日表",
        category="business",
        partition_column="stat_date",
    )
    empty_ads = TableAsset(
        datasource="doris_main",
        table_fqn="tianji_bi.empty_ads",
        name="空广告表",
        category="business",
        partition_column="stat_date",
    )
    await store.upsert_asset(AssetType.TABLE, ads, actor="alice")
    await store.upsert_asset(AssetType.TABLE, empty_ads, actor="alice")
    for col in ("stat_date", "cost_micros", "clicks", "revenue"):
        await store.upsert_asset(
            AssetType.COLUMN,
            ColumnAsset(table_ref=ads.table_ref, column_name=col, name=col),
            actor="alice",
        )
    for col in ("stat_date", "clicks"):
        await store.upsert_asset(
            AssetType.COLUMN,
            ColumnAsset(table_ref=empty_ads.table_ref, column_name=col, name=col),
            actor="alice",
        )

    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(
            code="realtime", name="实时投放", table_refs=[ads.table_ref, empty_ads.table_ref]
        ),
        actor="alice",
    )
    spend_v1 = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="广告花费",
        unit="USD",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(cost_micros) / 1000000.0")],
    )
    clicks_v1 = SingleMetricAsset(
        domain_code="realtime",
        code="clicks_cnt",
        name="点击数",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(clicks)")],
    )
    await store.upsert_asset(AssetType.METRIC, spend_v1, actor="alice")
    await store.upsert_asset(AssetType.METRIC, clicks_v1, actor="alice")
    await store.publish("realtime", actor="alice")

    # Edit area changes:
    # - clicks_cnt: renamed only (MUST be skipped!)
    # - ad_spend: modified formula
    # - broken_m: added with broken column (MUST be isolated as status='error')
    # - empty_m: added on empty partitioned table (MUST return status='ok', row_count=0)
    # - roas: added composite metric (MUST return status='skipped')
    await store.upsert_asset(
        AssetType.METRIC, clicks_v1.model_copy(update={"name": "总点击"}), actor="alice"
    )
    await store.upsert_asset(
        AssetType.METRIC,
        spend_v1.model_copy(
            update={
                "routes": [
                    MetricRoute(table_ref=ads.table_ref, expression="SUM(cost_micros) / 10000.0")
                ]
            }
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="broken_m",
            name="坏指标",
            additivity="additive",
            routes=[MetricRoute(table_ref=ads.table_ref, expression="SUM(boom_col)")],
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="empty_m",
            name="空表指标",
            additivity="additive",
            routes=[MetricRoute(table_ref=empty_ads.table_ref, expression="SUM(clicks)")],
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        CompositeMetricAsset(
            domain_code="realtime",
            code="roas",
            name="ROAS",
            additivity="non_additive",
            depends_on_tables=[ads.table_ref],
            depends_on_metrics=["ad_spend"],
            algorithm="收入/花费",
            reference_sql=(
                "SELECT SUM(revenue) / NULLIF(SUM(cost_micros), 0) FROM tianji_bi.ads_daily"
            ),
        ),
        actor="alice",
    )

    calls.clear()
    report = await wh_store.smoke_preview_domain("realtime")
    assert report.compared_against_version == 1
    assert report.skipped_unchanged_count == 1
    by_code = {item.metric_code: item for item in report.items}
    assert set(by_code) == {"ad_spend", "broken_m", "empty_m", "roas"}
    assert by_code["ad_spend"].status == "ok"
    assert by_code["ad_spend"].value == 12345.67
    assert by_code["ad_spend"].row_count == 42
    assert by_code["ad_spend"].partition_date == "2026-12-26"
    assert by_code["broken_m"].status == "error"
    assert "boom_col" in by_code["broken_m"].message
    assert by_code["empty_m"].status == "ok"
    assert by_code["empty_m"].row_count == 0
    assert by_code["empty_m"].value is None
    assert by_code["roas"].status == "skipped"
    assert not any("SUM(clicks)" in c for c in calls)


async def test_three_in_one_drift_patrol_recheck_sync_and_publish_rollback_resolution(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    calls: list[str] = []
    live_schemas: list[PhysicalTableSchema] = [_make_ads_schema()]

    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _MutableStubAdapter(
            cfg, schemas_provider=lambda: live_schemas, call_log=calls
        ),
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris主仓",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="dp_ro",
        ),
        actor="alice",
    )
    await wh_store.sync_tables("doris_main", tables=["ads_daily"], actor="alice")

    ads_ref = "doris_main:tianji_bi.ads_daily"
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时投放", table_refs=[ads_ref]),
        actor="alice",
    )
    spend = SingleMetricAsset(
        domain_code="realtime",
        code="ad_spend",
        name="广告花费",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads_ref, expression="SUM(cost_micros) / 1000000.0")],
    )
    clicks = SingleMetricAsset(
        domain_code="realtime",
        code="clicks_cnt",
        name="点击数",
        additivity="additive",
        routes=[MetricRoute(table_ref=ads_ref, expression="SUM(clicks)")],
    )
    roas = CompositeMetricAsset(
        domain_code="realtime",
        code="roas",
        name="ROAS",
        additivity="non_additive",
        depends_on_tables=[ads_ref],
        depends_on_metrics=["ad_spend"],
        algorithm="收入/花费",
        reference_sql="SELECT SUM(revenue) / NULLIF(SUM(cost_micros), 0) FROM tianji_bi.ads_daily",
    )
    vq = VerifiedQueryAsset(
        domain_code="realtime",
        code="daily_spend",
        question="每日花费",
        sql="SELECT stat_date, SUM(cost_micros) FROM tianji_bi.ads_daily GROUP BY stat_date",
    )
    for m in (spend, clicks, roas):
        await store.upsert_asset(AssetType.METRIC, m, actor="alice")
    await store.upsert_asset(AssetType.VERIFIED_QUERY, vq, actor="alice")
    v1 = await store.publish("realtime", actor="alice")

    # 1) Same-family widening (int -> bigint, varchar(50) -> varchar(255)) must NOT alert!
    live_schemas[0] = _make_ads_schema(
        clicks_type=("bigint", "bigint(20)"),
        country_type=("varchar", "varchar(255)"),
    )
    p_widen = await wh_store.patrol_schema_drift(datasource_code="doris_main")
    assert p_widen.changed_tables == (ads_ref,)
    assert p_widen.opened_issues == ()
    assert await wh_store.list_drift_issues(domain_code="realtime") == []

    # 2) Drop cost_micros -> online 1054 instant recheck flags ad_spend, roas, daily_spend ONLY!
    live_schemas[0] = _make_ads_schema(
        clicks_type=("bigint", "bigint(20)"),
        include_cost=False,
        country_type=("varchar", "varchar(255)"),
    )
    # Non-drift error (1317 timeout) does nothing.
    no_op = await wh_store.recheck_table_on_error(ads_ref, error_code=1317, error_message="timeout")
    assert no_op.checked_tables == 0

    recheck = await wh_store.recheck_table_on_error(
        ads_ref, error_code=1054, error_message="Unknown column 'cost_micros'"
    )
    assert recheck.checked_tables == 1
    active_issues = await wh_store.list_drift_issues(domain_code="realtime")
    assert {(i.asset_type, i.asset_key, i.drift_kind) for i in active_issues} == {
        (AssetType.METRIC, "realtime|ad_spend", "column_dropped"),
        (AssetType.METRIC, "realtime|roas", "column_dropped"),
        (AssetType.VERIFIED_QUERY, "realtime|daily_spend", "column_dropped"),
    }

    # 3) Repeated patrols do NOT duplicate rows and skip full inspect when unchanged.
    calls.clear()
    await wh_store.patrol_schema_drift(datasource_code="doris_main")
    await wh_store.patrol_schema_drift(datasource_code="doris_main")
    assert len(await wh_store.list_drift_issues(domain_code="realtime")) == 3
    assert not any(c.startswith("inspect:") for c in calls)

    # 4) Admin fixes edit-area assets and publishes v2 -> old alerts auto-resolved, v1 untouched!
    await store.upsert_asset(
        AssetType.METRIC,
        spend.model_copy(
            update={"routes": [MetricRoute(table_ref=ads_ref, expression="SUM(revenue)")]}
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        roas.model_copy(
            update={
                "reference_sql": (
                    "SELECT SUM(revenue) / NULLIF(SUM(clicks), 0) FROM tianji_bi.ads_daily"
                )
            }
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.VERIFIED_QUERY,
        vq.model_copy(
            update={
                "sql": "SELECT stat_date, SUM(clicks) FROM tianji_bi.ads_daily GROUP BY stat_date"
            }
        ),
        actor="alice",
    )
    await store.disable_asset(AssetType.COLUMN, f"{ads_ref}|cost_micros", actor="alice")
    await store.publish("realtime", actor="alice")

    assert await wh_store.list_drift_issues(domain_code="realtime") == []
    all_hist = await wh_store.list_drift_issues(domain_code="realtime", include_resolved=True)
    assert len(all_hist) == 3
    assert all(i.status == "resolved" and i.resolved_at is not None for i in all_hist)
    # Historical v1 snapshot remains immutable.
    v1_again = await store.get_release("realtime", v1.version)
    assert v1_again is not None
    assert v1_again.package == v1.package

    # 5) Rolling back to v1 (referencing dropped cost_micros) restores alerts.
    await store.rollback("realtime", 1, actor="alice")
    restored_issues = await wh_store.list_drift_issues(domain_code="realtime")
    assert len(restored_issues) == 3

    # 6) DBA adds cost_micros back -> manual sync_tables auto-resolves dropped alerts!
    live_schemas[0] = _make_ads_schema(
        clicks_type=("bigint", "bigint(20)"),
        include_cost=True,
        country_type=("varchar", "varchar(255)"),
    )
    await wh_store.sync_tables("doris_main", tables=["ads_daily"], actor="alice")
    assert await wh_store.list_drift_issues(domain_code="realtime") == []

    # 7) Incompatible cross-family type change (bigint -> varchar(64)) flags clicks_cnt ONLY.
    #    Publishing an unrelated metric edit MUST NOT falsely resolve clicks_cnt!
    live_schemas[0] = _make_ads_schema(
        clicks_type=("varchar", "varchar(64)"),
        include_cost=True,
        country_type=("varchar", "varchar(255)"),
    )
    p_break = await wh_store.patrol_schema_drift(datasource_code="doris_main")
    assert len(p_break.opened_issues) == 1
    assert p_break.opened_issues[0].asset_key == "realtime|clicks_cnt"
    assert p_break.opened_issues[0].drift_kind == "column_type_changed"

    # Unrelated publish leaves clicks_cnt incompatible.
    await store.upsert_asset(
        AssetType.METRIC, spend.model_copy(update={"name": "广告花费v2"}), actor="alice"
    )
    await store.publish("realtime", actor="alice")
    still_broken = await wh_store.list_drift_issues(domain_code="realtime")
    assert [i.asset_key for i in still_broken] == ["realtime|clicks_cnt"]

    # Reverting clicks back to bigint auto-resolves it.
    live_schemas[0] = _make_ads_schema(
        clicks_type=("bigint", "bigint(20)"),
        include_cost=True,
        country_type=("varchar", "varchar(255)"),
    )
    p_recover = await wh_store.patrol_schema_drift(datasource_code="doris_main")
    assert p_recover.resolved_count == 1
    assert await wh_store.list_drift_issues(domain_code="realtime") == []

    # 8) sync_tables(dry_run=False) catches same-data_type raw_type narrowing and recovery,
    #    while unchanged 1054 recheck reports empty changed_tables.
    live_schemas[0] = PhysicalTableSchema(
        database_name="tianji_bi",
        table_name="ads_daily",
        comment="广告日表",
        columns=tuple(
            PhysicalColumnInfo("revenue", "decimal", "decimal(10,0)", False, False, "收入")
            if c.column_name == "revenue"
            else c
            for c in live_schemas[0].columns
        ),
        key_model="UNIQUE_KEY",
        key_columns=("stat_date", "project_id"),
        partition_column="stat_date",
    )
    await wh_store.sync_tables("doris_main", tables=["ads_daily"], actor="alice")
    rev_issues = await wh_store.list_drift_issues(domain_code="realtime")
    assert any(
        i.column_name == "revenue" and i.drift_kind == "column_type_changed" for i in rev_issues
    )

    same_recheck = await wh_store.recheck_table_on_error(ads_ref, error_code=1054)
    assert same_recheck.changed_tables == ()

    live_schemas[0] = _make_ads_schema(
        clicks_type=("bigint", "bigint(20)"),
        include_cost=True,
        country_type=("varchar", "varchar(255)"),
    )
    await wh_store.sync_tables("doris_main", tables=["ads_daily"], actor="alice")
    assert await wh_store.list_drift_issues(domain_code="realtime") == []


async def test_mixed_case_column_dedup_and_domain_global_join_isolation(
    pg_engine: AsyncEngine,
) -> None:
    cipher = PasswordCipher([generate_fernet_key()])
    projects_cols = [
        PhysicalColumnInfo("ProjectId", "bigint", "bigint(20)", False, True, "项目ID"),
        PhysicalColumnInfo("ProjectName", "varchar", "varchar(64)", False, False, "项目名"),
        PhysicalColumnInfo("CostMicros", "bigint", "bigint(20)", False, False, "花费"),
    ]
    invoices_cols = [
        PhysicalColumnInfo("ProjectId", "bigint", "bigint(20)", False, True, "项目ID"),
        PhysicalColumnInfo("Amount", "decimal", "decimal(18,2)", False, False, "金额"),
    ]
    state = {"drop_project_id": False, "drop_cost": False}

    def schemas_provider() -> list[PhysicalTableSchema]:
        p_cols = [
            c
            for c in projects_cols
            if not (state["drop_cost"] and c.column_name == "CostMicros")
            and not (state["drop_project_id"] and c.column_name == "ProjectId")
        ]
        return [
            PhysicalTableSchema(
                database_name="tianji_bi",
                table_name="projects",
                comment="项目表",
                columns=tuple(p_cols),
                key_model="PRIMARY_KEY",
                key_columns=("ProjectId",),
                partition_column=None,
            ),
            PhysicalTableSchema(
                database_name="tianji_bi",
                table_name="invoices",
                comment="账单表",
                columns=tuple(invoices_cols),
                key_model="PRIMARY_KEY",
                key_columns=("ProjectId",),
                partition_column=None,
            ),
        ]

    store = SemanticAssetStore(pg_engine)
    wh_store = WarehouseSyncStore(
        pg_engine,
        cipher=cipher,
        adapter_factory=lambda cfg: _MutableStubAdapter(cfg, schemas_provider=schemas_provider),
    )
    await wh_store.upsert_datasource(
        DatasourceInput(
            code="doris_main",
            name="Doris主仓",
            engine="doris",
            host="127.0.0.1",
            port=19030,
            database_name="tianji_bi",
            username="dp_ro",
        ),
        actor="alice",
    )
    await wh_store.sync_tables("doris_main", tables=["projects", "invoices"], actor="alice")

    p_ref = "doris_main:tianji_bi.projects"
    i_ref = "doris_main:tianji_bi.invoices"
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="realtime", name="实时", table_refs=[p_ref]),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.METRIC,
        SingleMetricAsset(
            domain_code="realtime",
            code="proj_cost",
            name="项目花费",
            additivity="additive",
            routes=[MetricRoute(table_ref=p_ref, expression="SUM(CostMicros)")],
        ),
        actor="alice",
    )
    await store.upsert_asset(
        AssetType.DOMAIN,
        DomainAsset(code="finance", name="财务", table_refs=[p_ref, i_ref]),
        actor="alice",
    )
    fin_join = JoinAsset(
        left_table_ref=i_ref,
        right_table_ref=p_ref,
        on=[JoinCondition(left_column="ProjectId", right_column="ProjectId")],
        cardinality="many_to_one",
    )
    await store.upsert_asset(AssetType.JOIN, fin_join, actor="alice")
    await store.publish("realtime", actor="alice")
    await store.publish("finance", actor="alice")

    state["drop_cost"] = True
    state["drop_project_id"] = True
    await wh_store.patrol_schema_drift(datasource_code="doris_main")
    await wh_store.recheck_table_on_error(p_ref, error_code=1054)
    await store.rollback("realtime", 1, actor="alice")

    rt_issues = await wh_store.list_drift_issues(domain_code="realtime")
    assert [(i.asset_type, i.asset_key, i.column_name) for i in rt_issues] == [
        (AssetType.METRIC, "realtime|proj_cost", "costmicros")
    ]
    fin_issues = await wh_store.list_drift_issues(domain_code="finance")
    assert any(
        i.asset_type is AssetType.JOIN and i.asset_key == compute_asset_key(fin_join)
        for i in fin_issues
    )
