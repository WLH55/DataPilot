"""Live Apache Doris + PostgreSQL end-to-end governance API integration test."""

from __future__ import annotations

import os

import httpx
import pymysql
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from datapilot.api.app import create_app
from datapilot.api.deps import ApiServices
from datapilot.api.settings import ApiSettings
from datapilot.core.security import PasswordCipher, generate_fernet_key
from datapilot.data.executor import SafeQueryExecutor
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import SemanticRetriever
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore

pytestmark = pytest.mark.integration


def _doris_env() -> tuple[str, int, str, str, str]:
    host = os.environ.get("DATAPILOT_TEST_DORIS_HOST", "127.0.0.1")
    port = int(os.environ.get("DATAPILOT_TEST_DORIS_PORT", "19030"))
    user = os.environ.get("DATAPILOT_TEST_DORIS_USER", "root")
    password = os.environ.get("DATAPILOT_TEST_DORIS_PASSWORD", "")
    database = os.environ.get("DATAPILOT_TEST_DORIS_DB", "tianji_bi")
    try:
        conn = pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database,
            connect_timeout=3,
            read_timeout=5,
        )
        conn.close()
    except pymysql.MySQLError as exc:
        pytest.skip(f"Local Doris not reachable at {host}:{port}/{database}: {exc}")
    return host, port, user, password, database


def _unwrap(resp: httpx.Response) -> dict[str, object]:
    body = resp.json()
    assert body["code"] == "OK"
    assert body["message"] == "ok"
    assert body["request_id"] == resp.headers["X-Request-ID"]
    data = body["data"]
    assert isinstance(data, dict)
    return data


async def test_governance_api_live_doris_end_to_end(pg_engine: AsyncEngine) -> None:
    host, port, user, password, database = _doris_env()
    cipher = PasswordCipher([generate_fernet_key()])
    settings = ApiSettings(
        env="test",
        database_url="postgresql+psycopg://unused",
        admin_token="live-test-token",
        drift_patrol_interval_minutes=0,
    )
    services = ApiServices(
        settings=settings,
        engine=pg_engine,
        asset_store=SemanticAssetStore(pg_engine),
        warehouse_store=WarehouseSyncStore(pg_engine, cipher=cipher),
        proposal_store=SemanticProposalStore(pg_engine),
        retriever=SemanticRetriever(pg_engine),
        executor=SafeQueryExecutor(),
        owns_engine=False,
    )
    app = create_app(settings, services=services)
    headers = {"Authorization": "Bearer live-test-token", "X-Actor": "live_tester"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        # 1. Configure live Doris datasource and test connection.
        ds = await client.post(
            "/api/v1/semantic/datasources",
            headers=headers,
            json={
                "code": "doris_live",
                "name": "本地测试Doris",
                "engine": "doris",
                "host": host,
                "port": port,
                "database_name": database,
                "username": user,
                "password": password,
            },
        )
        assert ds.status_code == 200
        test_res = await client.post(
            "/api/v1/semantic/datasources/doris_live/test",
            headers={"Authorization": "Bearer live-test-token"},
        )
        assert test_res.status_code == 200
        assert _unwrap(test_res)["ok"] is True

        # 2. Preview & commit real tables from tianji_bi.
        target_tables = ["ads_google_ads_realtime_daily", "country_info"]
        preview = await client.post(
            "/api/v1/semantic/datasources/doris_live/sync",
            headers={"Authorization": "Bearer live-test-token"},
            json={"tables": target_tables, "preview": True},
        )
        assert preview.status_code == 200
        assert _unwrap(preview)["table_count"] == 2

        commit = await client.post(
            "/api/v1/semantic/datasources/doris_live/sync",
            headers=headers,
            json={"tables": target_tables, "preview": False},
        )
        assert commit.status_code == 200
        assert _unwrap(commit)["created_table_count"] == 2

        ads_ref = f"doris_live:{database}.ads_google_ads_realtime_daily"
        cty_ref = f"doris_live:{database}.country_info"

        # 3. Configure table partition column, domain, join, metric, watermark, probe, and publish.
        assert (
            await client.post(
                "/api/v1/semantic/assets",
                headers=headers,
                json={
                    "asset_type": "table",
                    "payload": {
                        "datasource": "doris_live",
                        "table_fqn": f"{database}.ads_google_ads_realtime_daily",
                        "name": "Google实时广告消耗日表",
                        "category": "business",
                        "partition_column": "stat_date",
                        "timezone": "Asia/Shanghai",
                        "lookback_days": 7,
                    },
                },
            )
        ).status_code == 200

        assert (
            await client.post(
                "/api/v1/semantic/assets",
                headers=headers,
                json={
                    "asset_type": "domain",
                    "payload": {
                        "code": "realtime_live",
                        "name": "实时看板",
                        "table_refs": [ads_ref, cty_ref],
                    },
                },
            )
        ).status_code == 200

        wm = await client.post(
            "/api/v1/semantic/watermarks/refresh",
            headers={"Authorization": "Bearer live-test-token"},
            json={"domain_code": "realtime_live"},
        )
        assert wm.status_code == 200
        wm_raw_items = _unwrap(wm)["items"]
        assert isinstance(wm_raw_items, list)
        wm_items = {item["table_ref"]: item["watermark_date"] for item in wm_raw_items}
        watermark_date = wm_items.get(ads_ref)
        assert watermark_date is not None

        join_res = await client.post(
            "/api/v1/semantic/assets",
            headers=headers,
            json={
                "asset_type": "join",
                "payload": {
                    "scope": "realtime_live",
                    "left_table_ref": ads_ref,
                    "right_table_ref": cty_ref,
                    "on": [{"left_column": "country_code", "right_column": "country_code"}],
                    "cardinality": "many_to_one",
                    "note": "关联国家维度",
                },
            },
        )
        assert join_res.status_code == 200
        probe = await client.post(
            "/api/v1/semantic/joins/probe",
            headers={"Authorization": "Bearer live-test-token"},
            json={"join_key": _unwrap(join_res)["asset_key"]},
        )
        assert probe.status_code == 200
        assert _unwrap(probe)["fanout_detected"] is False

        assert (
            await client.post(
                "/api/v1/semantic/assets",
                headers=headers,
                json={
                    "asset_type": "metric",
                    "payload": {
                        "domain_code": "realtime_live",
                        "code": "ad_spend",
                        "kind": "single",
                        "name": "广告消耗",
                        "additivity": "additive",
                        "unit": "USD",
                        "routes": [
                            {
                                "table_ref": ads_ref,
                                "expression": "SUM(cost_micros) / 1000000.0",
                            }
                        ],
                    },
                },
            )
        ).status_code == 200

        smoke = await client.post(
            "/api/v1/semantic/domains/realtime_live/smoke-preview",
            headers={"Authorization": "Bearer live-test-token"},
        )
        assert smoke.status_code == 200
        smoke_items = _unwrap(smoke)["items"]
        assert isinstance(smoke_items, list)
        assert smoke_items[0]["status"] == "ok"

        pub = await client.post(
            "/api/v1/semantic/domains/realtime_live/publish",
            headers=headers,
        )
        assert pub.status_code == 200
        assert _unwrap(pub)["version"] == 1

        # 4. Run real Doris SQL through playground SafeQueryExecutor.
        run = await client.post(
            "/api/v1/semantic/playground/run-sql",
            headers={"Authorization": "Bearer live-test-token"},
            json={
                "domain_code": "realtime_live",
                "sql": (
                    f"SELECT stat_date, SUM(cost_micros) / 1000000.0 AS ad_spend "
                    f"FROM {database}.ads_google_ads_realtime_daily "
                    f"WHERE stat_date = '{watermark_date}' "
                    f"GROUP BY stat_date"
                ),
                "max_rows": 10,
            },
        )
        assert run.status_code == 200
        body = _unwrap(run)
        assert body["status"] == "ok"
        assert body["lane"] == "green"
        cost_check = body["cost_check"]
        assert isinstance(cost_check, dict) and cost_check["passed"] is True
        rows = body["rows"]
        assert isinstance(rows, list) and len(rows) == 1
