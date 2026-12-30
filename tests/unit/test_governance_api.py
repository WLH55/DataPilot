"""Offline FastAPI governance API tests using httpx ASGITransport and PostgreSQL."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.app import create_app
from datapilot.api.deps import ApiServices
from datapilot.api.scheduler import (
    PATROL_ADVISORY_LOCK_KEY,
    BackgroundPatrolScheduler,
    run_patrol_cycle_once,
)
from datapilot.api.settings import ApiSettings
from datapilot.core.security import PasswordCipher, generate_fernet_key
from datapilot.data.adapters.base import (
    CostCheckConfig,
    CostCheckResult,
    PhysicalColumnInfo,
    PhysicalTableSchema,
    WarehouseAdapter,
)
from datapilot.data.executor import SafeQueryExecutor
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import SemanticRetriever
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore


class _StubDorisAdapter(WarehouseAdapter):
    engine_type = "doris"

    def _validate_catalog_and_db(self, database: str | None, catalog: str | None) -> str:
        return database or self._config.database_name

    def _configure_session(self, conn: Any, *, database: str | None = None) -> None:
        return None

    def _inspect_tables_sync(
        self,
        database: str,
        tables: tuple[str, ...],
        prefixes: tuple[str, ...],
        all_tables: bool,
    ) -> list[PhysicalTableSchema]:
        all_schemas = [
            PhysicalTableSchema(
                database_name=database,
                table_name="ads_daily",
                comment="广告消耗日表",
                columns=(
                    PhysicalColumnInfo("stat_date", "date", "date", False, True, "统计日期"),
                    PhysicalColumnInfo("country_id", "int", "int", False, True, "国家ID"),
                    PhysicalColumnInfo(
                        "cost_micros", "bigint", "bigint", False, False, "花费微美元"
                    ),
                    PhysicalColumnInfo("asset_type", "int", "int", True, False, "素材类型"),
                ),
                key_model="AGGREGATE_KEY",
                key_columns=("stat_date", "country_id"),
                partition_column="stat_date",
            ),
            PhysicalTableSchema(
                database_name=database,
                table_name="country_dim",
                comment="国家字典表",
                columns=(
                    PhysicalColumnInfo("id", "int", "int", False, True, "国家ID"),
                    PhysicalColumnInfo("country_code", "varchar", "varchar(16)", False, False, ""),
                ),
                key_model="UNIQUE_KEY",
                key_columns=("id",),
                partition_column=None,
            ),
        ]
        if all_tables:
            return all_schemas
        matched: list[PhysicalTableSchema] = []
        for tbl in all_schemas:
            if tbl.table_name in tables or any(tbl.table_name.startswith(p) for p in prefixes):
                matched.append(tbl)
        return matched

    async def fetch_rows(
        self,
        sql: str,
        params: Sequence[Any] | None = None,
        *,
        max_rows: int = 20,
        database: str | None = None,
        catalog: str | None = None,
    ) -> list[dict[str, Any]]:
        upper = sql.upper()
        if "SELECT 1" in upper:
            return [{"ok": 1}]
        if "MAX(" in upper and "STAT_DATE" in upper:
            return [{"max_part": "2026-12-26"}]
        if "COUNT(DISTINCT" in upper:
            return [{"total_rows": 3, "non_null_rows": 3, "distinct_keys": 3}]
        if "GROUP BY" in upper and "HAVING COUNT(*)" in upper:
            return []
        if "AS AD_SPEND" in upper:
            return [{"stat_date": "2026-12-26", "asset_type": 2, "ad_spend": 12.5}]
        return [{"stat_date": "2026-12-26", "cost_micros": 12500000, "asset_type": 2}]

    async def probe_max_value(
        self,
        *,
        partition_column: str,
        database: str | None = None,
        table_name: str | None = None,
        view_sql: str | None = None,
        catalog: str | None = None,
    ) -> Any:
        return "2026-12-26"

    async def fetch_table_column_signatures(
        self,
        *,
        table_names: Sequence[str],
        database: str | None = None,
        catalog: str | None = None,
    ) -> dict[str, tuple[tuple[str, str, str], ...]]:
        out: dict[str, tuple[tuple[str, str, str], ...]] = {}
        for tbl in self._inspect_tables_sync(database or "tianji_bi", (), (), True):
            if tbl.table_name in table_names:
                out[tbl.table_name] = tuple(
                    (c.column_name, c.data_type, c.raw_type) for c in tbl.columns
                )
        return out

    def _check_cost_sync(
        self,
        database: str,
        safe_sql: str,
        config: CostCheckConfig,
        *,
        single_row_cross_join_safe: bool,
        safe_cross_join_count: int | None = None,
    ) -> CostCheckResult:
        return CostCheckResult(
            passed=True,
            max_hit_partitions=1,
            scanned_rows_estimate=10,
            raw_plan="VOlapScanNode partitions=1/30 cardinality=10",
        )


def _unwrap(resp: httpx.Response) -> Any:
    """Assert unified success envelope and X-Request-ID header, returning payload data."""
    body = resp.json()
    assert body["code"] == "OK"
    assert body["message"] == "ok"
    assert body["request_id"]
    assert body["request_id"] == resp.headers["X-Request-ID"]
    return body["data"]


def _assert_error(
    resp: httpx.Response,
    *,
    status_code: int,
    code: str,
) -> dict[str, Any]:
    """Assert unified error envelope preserving HTTP status and X-Request-ID."""
    assert resp.status_code == status_code
    body = resp.json()
    assert body["code"] == code
    assert isinstance(body["message"], str) and body["message"]
    assert body["data"] is None
    assert isinstance(body["issues"], list)
    assert body["request_id"]
    assert body["request_id"] == resp.headers["X-Request-ID"]
    return body


def _make_test_app(
    pg_engine: AsyncEngine,
    *,
    admin_token: str | None = "secret-admin-token",
    dev_allow_anonymous: bool = False,
) -> tuple[Any, ApiServices]:
    cipher = PasswordCipher([generate_fernet_key()])
    settings = ApiSettings(
        env="test",
        database_url="postgresql+psycopg://unused",
        admin_token=admin_token,
        dev_allow_anonymous=dev_allow_anonymous,
        drift_patrol_interval_minutes=0,
    )
    services = ApiServices(
        settings=settings,
        engine=pg_engine,
        asset_store=SemanticAssetStore(pg_engine),
        warehouse_store=WarehouseSyncStore(
            pg_engine,
            cipher=cipher,
            adapter_factory=lambda cfg: _StubDorisAdapter(cfg),
        ),
        proposal_store=SemanticProposalStore(pg_engine),
        retriever=SemanticRetriever(pg_engine),
        executor=SafeQueryExecutor(),
        owns_engine=False,
    )
    app = create_app(settings, services=services)
    return app, services


async def test_auth_fail_closed_and_actor_enforcement(pg_engine: AsyncEngine) -> None:
    # 1. Neither token nor dev_allow_anonymous -> fail closed 503, health stays public 200.
    unconfigured_app, _ = _make_test_app(
        pg_engine,
        admin_token=None,
        dev_allow_anonymous=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unconfigured_app),
        base_url="http://test",
    ) as client:
        h = await client.get("/api/v1/health")
        assert h.status_code == 200
        health_data = _unwrap(h)
        assert health_data["auth_mode"] == "unconfigured"
        assert health_data["env"] == "test"

        denied = await client.get("/api/v1/semantic/domains")
        _assert_error(denied, status_code=503, code="SERVICE_UNAVAILABLE")

    # 2. Token configured -> missing / wrong token gets 401; valid token works; missing actor 400.
    app, _ = _make_test_app(pg_engine, admin_token="top-secret-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        _assert_error(
            await client.get("/api/v1/semantic/domains"),
            status_code=401,
            code="UNAUTHORIZED",
        )
        _assert_error(
            await client.get(
                "/api/v1/semantic/domains",
                headers={"Authorization": "Bearer wrong"},
            ),
            status_code=401,
            code="UNAUTHORIZED",
        )

        auth_headers = {"Authorization": "Bearer top-secret-token"}
        ok = await client.get("/api/v1/semantic/domains", headers=auth_headers)
        assert ok.status_code == 200
        assert _unwrap(ok) == []

        no_actor = await client.post(
            "/api/v1/semantic/assets",
            headers=auth_headers,
            json={"asset_type": "domain", "payload": {"name": "实时看板"}},
        )
        _assert_error(no_actor, status_code=400, code="BAD_REQUEST")


async def test_api_response_envelope_request_id_and_error_mapping(
    pg_engine: AsyncEngine,
) -> None:
    app, _ = _make_test_app(pg_engine, admin_token="tok-env")

    @app.get("/api/v1/test-boom")
    async def _boom() -> dict[str, Any]:
        raise RuntimeError("super-secret-db-stack")

    auth = {"Authorization": "Bearer tok-env"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        # Valid incoming X-Request-ID is echoed cleanly
        h = await client.get("/api/v1/health", headers={"X-Request-ID": "trace-custom-01"})
        assert h.status_code == 200
        assert h.headers["X-Request-ID"] == "trace-custom-01"
        assert h.json()["request_id"] == "trace-custom-01"

        # Invalid incoming X-Request-ID is replaced with generated req_*
        h_bad = await client.get("/api/v1/health", headers={"X-Request-ID": "bad id with space"})
        assert h_bad.status_code == 200
        assert h_bad.headers["X-Request-ID"].startswith("req_")

        # Missing resource -> 404 NOT_FOUND
        not_found = await client.get("/api/v1/semantic/datasources/no_such_ds", headers=auth)
        _assert_error(not_found, status_code=404, code="NOT_FOUND")

        # Unknown route -> 404 NOT_FOUND
        unknown = await client.get("/api/v1/does-not-exist", headers=auth)
        _assert_error(unknown, status_code=404, code="NOT_FOUND")

        # Unhandled exception -> 500 INTERNAL_ERROR without leaking traceback/message
        boom = await client.get("/api/v1/test-boom", headers={"X-Request-ID": "trace-500"})
        err_500 = _assert_error(boom, status_code=500, code="INTERNAL_ERROR")
        assert err_500["request_id"] == "trace-500"
        assert "super-secret-db-stack" not in err_500["message"]


async def test_full_governance_api_workflow(pg_engine: AsyncEngine) -> None:
    app, _ = _make_test_app(pg_engine, admin_token="tok-1")
    headers = {"Authorization": "Bearer tok-1", "X-Actor": "alice"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        # 1. Datasource upsert + password redaction + update keeping existing password + test conn.
        ds_res = await client.post(
            "/api/v1/semantic/datasources",
            headers=headers,
            json={
                "code": "doris_main",
                "name": "主数仓",
                "engine": "doris",
                "host": "127.0.0.1",
                "port": 19030,
                "database_name": "tianji_bi",
                "username": "ro_user",
                "password": "my-secret-password",
            },
        )
        assert ds_res.status_code == 200
        ds_body = _unwrap(ds_res)
        assert "password" not in ds_body
        assert "encrypted_password" not in ds_body

        ds_upd = await client.post(
            "/api/v1/semantic/datasources",
            headers=headers,
            json={
                "code": "doris_main",
                "name": "主数仓-更新",
                "engine": "doris",
                "host": "127.0.0.1",
                "port": 19030,
                "database_name": "tianji_bi",
                "username": "ro_user",
            },
        )
        assert ds_upd.status_code == 200
        assert _unwrap(ds_upd)["name"] == "主数仓-更新"

        ping = await client.post(
            "/api/v1/semantic/datasources/doris_main/test",
            headers={"Authorization": "Bearer tok-1"},
        )
        assert ping.status_code == 200
        assert _unwrap(ping)["ok"] is True

        # 2. Preview-first table sync: preview=true works without X-Actor and writes zero rows.
        sync_preview = await client.post(
            "/api/v1/semantic/datasources/doris_main/sync",
            headers={"Authorization": "Bearer tok-1"},
            json={"all_tables": True, "preview": True},
        )
        assert sync_preview.status_code == 200
        sync_preview_data = _unwrap(sync_preview)
        assert sync_preview_data["preview"] is True
        assert sync_preview_data["created_table_count"] == 2
        assert (
            _unwrap(
                await client.get(
                    "/api/v1/semantic/assets",
                    params={"asset_type": "table"},
                    headers={"Authorization": "Bearer tok-1"},
                )
            )
            == []
        )

        sync_commit = await client.post(
            "/api/v1/semantic/datasources/doris_main/sync",
            headers=headers,
            json={"all_tables": True, "preview": False},
        )
        assert sync_commit.status_code == 200
        assert _unwrap(sync_commit)["created_table_count"] == 2

        # 3. Domain + Table settings + Value Anchor + Join + Metric (with blank code auto-gen).
        ads_ref = "doris_main:tianji_bi.ads_daily"
        cty_ref = "doris_main:tianji_bi.country_dim"
        dom = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "domain",
                "payload": {
                    "code": "realtime",
                    "name": "实时看板",
                    "table_refs": [ads_ref, cty_ref],
                },
            },
        )
        assert dom.status_code == 200

        # Add value anchor for asset_type=2 -> 视频
        va = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "value_anchor",
                "payload": {
                    "table_ref": ads_ref,
                    "column_name": "asset_type",
                    "raw_value": "2",
                    "label": "视频",
                    "synonyms": ["video"],
                },
            },
        )
        assert va.status_code == 200

        # Join + Live Probe
        join_res = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "join",
                "payload": {
                    "scope": "realtime",
                    "left_table_ref": ads_ref,
                    "right_table_ref": cty_ref,
                    "on": [{"left_column": "country_id", "right_column": "id"}],
                    "cardinality": "many_to_one",
                    "note": "关联国家维度",
                },
            },
        )
        assert join_res.status_code == 200
        join_key = _unwrap(join_res)["asset_key"]

        probe = await client.post(
            "/api/v1/semantic/joins/probe",
            headers={"Authorization": "Bearer tok-1"},
            json={"join_key": join_key},
        )
        assert probe.status_code == 200
        assert _unwrap(probe)["fanout_detected"] is False

        # Metric with blank code -> auto-generated CodeStr
        metric_auto = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "metric",
                "payload": {
                    "domain_code": "realtime",
                    "code": "   ",
                    "kind": "single",
                    "name": "广告消耗",
                    "additivity": "additive",
                    "unit": "USD",
                    "routes": [
                        {"table_ref": ads_ref, "expression": "SUM(cost_micros) / 1000000.0"}
                    ],
                },
            },
        )
        assert metric_auto.status_code == 200
        auto_code = _unwrap(metric_auto)["content"]["code"]
        assert auto_code.startswith("metric_")

        # Add official metric with readable code ad_spend for playground test
        m_official = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "metric",
                "payload": {
                    "domain_code": "realtime",
                    "code": "ad_spend",
                    "kind": "single",
                    "name": "官方广告消耗",
                    "additivity": "additive",
                    "unit": "USD",
                    "routes": [
                        {"table_ref": ads_ref, "expression": "SUM(cost_micros) / 1000000.0"}
                    ],
                },
            },
        )
        assert m_official.status_code == 200

        # Impact analysis on ads_daily
        impact = await client.get(
            "/api/v1/semantic/impact",
            headers={"Authorization": "Bearer tok-1"},
            params={"asset_type": "table", "asset_key": ads_ref},
        )
        assert impact.status_code == 200
        assert len(_unwrap(impact)["items"]) >= 2

        # Watermark refresh + Lint + Smoke Preview + Publish v1 & v2 + Rollback to v1
        wm = await client.post(
            "/api/v1/semantic/watermarks/refresh",
            headers={"Authorization": "Bearer tok-1"},
            json={"domain_code": "realtime"},
        )
        assert wm.status_code == 200
        assert _unwrap(wm)["count"] == 2

        lint = await client.get(
            "/api/v1/semantic/domains/realtime/lint",
            headers={"Authorization": "Bearer tok-1"},
        )
        assert lint.status_code == 200
        assert _unwrap(lint)["ok"] is True

        smoke = await client.post(
            "/api/v1/semantic/domains/realtime/smoke-preview",
            headers={"Authorization": "Bearer tok-1"},
        )
        assert smoke.status_code == 200
        assert len(_unwrap(smoke)["items"]) == 2

        pub1 = await client.post(
            "/api/v1/semantic/domains/realtime/publish",
            headers=headers,
        )
        assert pub1.status_code == 200
        assert _unwrap(pub1)["version"] == 1

        # Add a rule -> Publish v2 -> Rollback to v1
        rule_res = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "rule",
                "payload": {
                    "domain_code": "realtime",
                    "name": "视频素材规则",
                    "description": "视频素材对应 asset_type=2",
                    "sql_condition": "asset_type = 2",
                },
            },
        )
        assert rule_res.status_code == 200
        pub2 = await client.post(
            "/api/v1/semantic/domains/realtime/publish",
            headers=headers,
        )
        assert pub2.status_code == 200
        assert _unwrap(pub2)["version"] == 2

        rb = await client.post(
            "/api/v1/semantic/domains/realtime/rollback",
            headers=headers,
            json={"version": 1},
        )
        assert rb.status_code == 200
        assert _unwrap(rb)["version"] == 1

        # Domain summary shows v1 active
        dom_cards = _unwrap(
            await client.get(
                "/api/v1/semantic/domains",
                headers={"Authorization": "Bearer tok-1"},
            )
        )
        assert len(dom_cards) == 1
        assert dom_cards[0]["active_version"] == 1
        assert dom_cards[0]["asset_counts"]["metric"] == 2

        # YAML export & preview import
        exported = await client.get(
            "/api/v1/semantic/domains/realtime/yaml/export",
            headers={"Authorization": "Bearer tok-1"},
        )
        assert exported.status_code == 200
        yaml_text = _unwrap(exported)["yaml_text"]
        yaml_preview = await client.post(
            "/api/v1/semantic/yaml/import",
            headers={"Authorization": "Bearer tok-1"},
            json={"yaml_text": yaml_text, "preview": True},
        )
        assert yaml_preview.status_code == 200
        assert _unwrap(yaml_preview)["unchanged_count"] >= 4

        # Playground: retrieve + check-sql (blocked) + run-sql (allowed with Chinese translation)
        ret = await client.post(
            "/api/v1/semantic/playground/retrieve",
            headers={"Authorization": "Bearer tok-1"},
            json={"query": "广告消耗 视频", "domain_code": "realtime"},
        )
        assert ret.status_code == 200
        ret_data = _unwrap(ret)
        assert ret_data["status"] == "ok"
        assert len(ret_data["metrics"]) >= 1

        blocked_sql = await client.post(
            "/api/v1/semantic/playground/check-sql",
            headers={"Authorization": "Bearer tok-1"},
            json={
                "domain_code": "realtime",
                "sql": "DELETE FROM tianji_bi.ads_daily",
            },
        )
        assert blocked_sql.status_code == 200
        assert _unwrap(blocked_sql)["decision"]["passed"] is False

        run_ok = await client.post(
            "/api/v1/semantic/playground/run-sql",
            headers={"Authorization": "Bearer tok-1"},
            json={
                "domain_code": "realtime",
                "sql": (
                    "SELECT stat_date, asset_type, SUM(cost_micros)/1000000.0 AS ad_spend "
                    "FROM tianji_bi.ads_daily "
                    "WHERE stat_date = '2026-12-26' "
                    "GROUP BY stat_date, asset_type"
                ),
            },
        )
        assert run_ok.status_code == 200
        run_body = _unwrap(run_ok)
        assert run_body["status"] == "ok"
        assert run_body["lane"] == "green"
        assert run_body["display_rows"][0]["asset_type"] == "视频"
        col_headers = {col["key"]: col["display_name"] for col in run_body["columns"]}
        assert col_headers["asset_type"] == "素材类型"
        assert col_headers["ad_spend"] == "官方广告消耗 (USD)"

        # Max rows cap > 500 must fail validation (422)
        too_many = await client.post(
            "/api/v1/semantic/playground/run-sql",
            headers={"Authorization": "Bearer tok-1"},
            json={
                "domain_code": "realtime",
                "sql": "SELECT stat_date FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'",
                "max_rows": 501,
            },
        )
        err_422 = _assert_error(too_many, status_code=422, code="VALIDATION_ERROR")
        assert len(err_422["issues"]) >= 1

        # Proposals Inbox end-to-end (create -> list -> approve -> 409 on duplicate)
        prop_create = await client.post(
            "/api/v1/semantic/proposals",
            headers=headers,
            json={
                "domain_code": "realtime",
                "proposal_type": "verified_query",
                "title": "昨日分素材消耗",
                "payload": {
                    "question": "昨天分素材类型广告消耗",
                    "sql": (
                        "SELECT asset_type, SUM(cost_micros)/1000000.0 AS ad_spend "
                        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' "
                        "GROUP BY asset_type"
                    ),
                },
                "source_sql": "SELECT asset_type FROM tianji_bi.ads_daily",
                "rationale": "高频日报查询",
            },
        )
        assert prop_create.status_code == 201
        prop_id = _unwrap(prop_create)["id"]

        prop_approve = await client.post(
            f"/api/v1/semantic/proposals/{prop_id}/approve",
            headers=headers,
            json={"review_note": "通过"},
        )
        assert prop_approve.status_code == 200
        prop_approve_data = _unwrap(prop_approve)
        assert prop_approve_data["proposal"]["status"] == "approved"
        assert prop_approve_data["asset"]["asset_type"] == "verified_query"

        prop_dup = await client.post(
            f"/api/v1/semantic/proposals/{prop_id}/approve",
            headers=headers,
            json={},
        )
        _assert_error(prop_dup, status_code=409, code="CONFLICT")


async def test_patrol_scheduler_default_off_and_advisory_lock(pg_engine: AsyncEngine) -> None:
    _, services = _make_test_app(pg_engine, admin_token="tok-1")

    scheduler = BackgroundPatrolScheduler(
        engine=pg_engine,
        warehouse_store=services.warehouse_store,
        asset_store=services.asset_store,
        interval_minutes=0,
    )
    scheduler.start()
    assert scheduler.is_running is False
    await scheduler.stop()

    # Hold the advisory lock on another connection -> patrol cycle must skip cleanly.
    async with pg_engine.connect() as holder:
        locked = (
            await holder.execute(
                text("SELECT pg_try_advisory_lock(:key)"),
                {"key": PATROL_ADVISORY_LOCK_KEY},
            )
        ).scalar()
        assert locked is True
        try:
            skipped = await run_patrol_cycle_once(
                pg_engine,
                services.warehouse_store,
                services.asset_store,
            )
            assert skipped.acquired_lock is False
        finally:
            await holder.execute(
                text("SELECT pg_advisory_unlock(:key)"),
                {"key": PATROL_ADVISORY_LOCK_KEY},
            )
            await holder.commit()

    # After lock release, patrol cycle acquires lock and completes cleanly.
    ran = await run_patrol_cycle_once(
        pg_engine,
        services.warehouse_store,
        services.asset_store,
    )
    assert ran.acquired_lock is True
    assert ran.errors == ()


async def test_security_regressions_actor_empty_whitelist_cross_ds_and_rls_leak(
    pg_engine: AsyncEngine,
) -> None:
    app, _ = _make_test_app(pg_engine, admin_token="tok-sec")
    auth = {"Authorization": "Bearer tok-sec"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        # 1. Percent-encoded Chinese X-Actor succeeds; control characters rejected with 400.
        bad_actor = await client.post(
            "/api/v1/semantic/assets",
            headers={**auth, "X-Actor": "alice%00evil"},
            json={"asset_type": "domain", "payload": {"code": "sec_dom", "name": "安全域"}},
        )
        assert bad_actor.status_code == 400

        zh_actor = await client.post(
            "/api/v1/semantic/assets",
            headers={**auth, "X-Actor": "%E5%BC%A0%E4%B8%89"},
            json={
                "asset_type": "domain",
                "payload": {
                    "code": "sec_dom",
                    "name": "安全域",
                    "table_refs": ["ds_a:bi.ads_daily"],
                },
            },
        )
        assert zh_actor.status_code == 200
        assert _unwrap(zh_actor)["updated_by"] == "张三"

        # Seed table with confidential RLS column and disabled datasource.
        for payload_type, payload in (
            (
                "table",
                {
                    "datasource": "ds_a",
                    "table_fqn": "bi.ads_daily",
                    "name": "广告表",
                    "category": "business",
                    "partition_column": "stat_date",
                },
            ),
            (
                "column",
                {
                    "table_ref": "ds_a:bi.ads_daily",
                    "column_name": "stat_date",
                    "name": "日期",
                },
            ),
            (
                "column",
                {
                    "table_ref": "ds_a:bi.ads_daily",
                    "column_name": "secret_tenant",
                    "name": "机密租户",
                    "privacy": "confidential",
                    "rls_dimension": "tenant",
                },
            ),
        ):
            r = await client.post(
                "/api/v1/semantic/assets",
                headers={**auth, "X-Actor": "admin"},
                json={"asset_type": payload_type, "payload": payload},
            )
            assert r.status_code == 200

        assert (
            await client.post(
                "/api/v1/semantic/domains/sec_dom/publish",
                headers={**auth, "X-Actor": "admin"},
            )
        ).status_code == 200

        # 2. allowed_table_refs=[] MUST return no_access (never fall back to unrestricted).
        empty_wl = await client.post(
            "/api/v1/semantic/playground/retrieve",
            headers=auth,
            json={"query": "广告表", "domain_code": "sec_dom", "allowed_table_refs": []},
        )
        assert empty_wl.status_code == 200
        empty_wl_data = _unwrap(empty_wl)
        assert empty_wl_data["status"] == "no_access"
        assert empty_wl_data["tables"] == []

        # 3. Normal retrieve MUST NOT expose confidential rls_columns (repr=False stripped).
        normal_ret = await client.post(
            "/api/v1/semantic/playground/retrieve",
            headers=auth,
            json={"query": "广告表", "domain_code": "sec_dom"},
        )
        assert normal_ret.status_code == 200
        normal_ret_data = _unwrap(normal_ret)
        assert len(normal_ret_data["tables"]) == 1
        assert "rls_columns" not in normal_ret_data["tables"][0]

        # 4. Cross-datasource execution attempt in run-sql MUST be rejected (400).
        cross_ds = await client.post(
            "/api/v1/semantic/playground/run-sql",
            headers=auth,
            json={
                "domain_code": "sec_dom",
                "datasource_code": "unrelated_prod_ds",
                "sql": "SELECT stat_date FROM bi.ads_daily WHERE stat_date = '2026-12-26'",
                "rls_bypass": True,
            },
        )
        _assert_error(cross_ds, status_code=400, code="BAD_REQUEST")

        # 5. Disabled datasource test & sync MUST NOT produce HTTP 500.
        await client.post(
            "/api/v1/semantic/datasources",
            headers={**auth, "X-Actor": "admin"},
            json={
                "code": "ds_a",
                "name": "主库A",
                "engine": "doris",
                "host": "127.0.0.1",
                "port": 19030,
                "database_name": "bi",
                "username": "ro",
                "password": "pw",
            },
        )
        await client.post(
            "/api/v1/semantic/datasources/ds_a/disable",
            headers={**auth, "X-Actor": "admin"},
        )
        test_disabled = await client.post("/api/v1/semantic/datasources/ds_a/test", headers=auth)
        assert test_disabled.status_code == 200
        assert _unwrap(test_disabled)["ok"] is False

        sync_disabled = await client.post(
            "/api/v1/semantic/datasources/ds_a/sync",
            headers=auth,
            json={"all_tables": True, "preview": True},
        )
        _assert_error(sync_disabled, status_code=400, code="BAD_REQUEST")
