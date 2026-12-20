"""Comprehensive offline HTTP/SSE tests for all DataPilot FastAPI workbench and admin routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
from httpx import ASGITransport

from datapilot.agent.state import (
    AgentEvent,
    AgentEventType,
    AgentTurnRequest,
    AgentTurnResult,
    ChartBlockPayload,
    SqlExecutionEventPayload,
)
from datapilot.api import (
    ApiSettings,
    DemoAccountHint,
    LocalPasswordAuthProvider,
    RlsScopeInput,
    RoleTableGrantRecord,
    SemanticTableAssetSummary,
    WorkbenchRuntime,
    create_app,
    ensure_default_roles,
    hash_password,
)
from datapilot.core.contracts import (
    Additivity,
    ChartEncodings,
    ChartSpec,
    ChartType,
    DataObjectMeta,
)
from datapilot.data.storage import ParquetStore
from datapilot.memory import LineageManager
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    MetricRoute,
    SemanticBundle,
    SemanticMetric,
    TableCatalogEntry,
)
from tests.unit.fake_store import FakeWorkbenchStore

CSRF_HEADERS: dict[str, str] = {"X-Requested-With": "DataPilot"}
_TEST_PASS = "UnitTest_Credential_2026!"


def _parse_sse_events(body_text: str) -> list[tuple[str, dict[str, Any]]]:
    normalized = body_text.replace("\r\n", "\n").replace("\r", "\n")
    events: list[tuple[str, dict[str, Any]]] = []
    for raw_frame in normalized.split("\n\n"):
        frame = raw_frame.strip()
        if not frame:
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in frame.split("\n"):
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].lstrip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


class _StubSemanticStore:
    def __init__(self, bundle: SemanticBundle) -> None:
        self._bundle = bundle

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle:
        del datasource_id
        return self._bundle


class _ScriptedOrchestrator:
    """Deterministic fake orchestrator emitting SQL, Chart, and AgentTurnResult."""

    def __init__(
        self,
        *,
        parquet_store: ParquetStore,
        lineage_manager: LineageManager,
    ) -> None:
        self._parquet_store = parquet_store
        self._lineage = lineage_manager
        self.seen_requests: list[AgentTurnRequest] = []

    async def _materialize_sample_object(
        self,
        *,
        obj_id: str,
        session_id: str,
        user_id: str,
    ) -> DataObjectMeta:
        table = pa.table(
            {
                "stat_date": ["2026-12-08", "2026-12-09", "2026-12-10"],
                "country": ["US", "US", "US"],
                "spend": [1200.5, 1500.0, 1800.25],
                "clicks": [310, 420, 515],
            }
        )
        meta = self._parquet_store.write_arrow_table(
            obj_id,
            table,
            source_kind="warehouse",
            column_additivity={
                "spend": Additivity.ADDITIVE,
                "clicks": Additivity.ADDITIVE,
            },
        )
        await self._lineage.record_object(meta, session_id=session_id, user_id=user_id)
        return meta

    async def run_stream(
        self,
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        self.seen_requests.append(request)
        tid = trace_id or "trace_unit"
        sid = request.session_id

        obj_id = f"obj_fast_{sid[-6:]}"
        meta = await self._materialize_sample_object(
            obj_id=obj_id,
            session_id=sid,
            user_id=request.user_context.user_id,
        )
        sql_payload = SqlExecutionEventPayload(
            tool_name="run_warehouse_sql",
            datasource_id="ds_doris",
            engine="doris",
            raw_sql="SELECT stat_date, SUM(spend) AS spend FROM fact_ad_spend GROUP BY stat_date",
            executed_sql=(
                "SELECT stat_date, SUM(spend) AS spend FROM "
                "(SELECT * FROM fact_ad_spend WHERE country = 'US') AS _rls GROUP BY stat_date"
            ),
            rls_applied=True,
            obj_id=obj_id,
            row_count=3,
            elapsed_ms=14.2,
            decision="allowed",
        )
        chart_payload = ChartBlockPayload(
            spec=ChartSpec(
                chart_type=ChartType.LINE,
                obj_id=obj_id,
                title="US 投放花费趋势",
                encodings=ChartEncodings(x="stat_date", y=("spend",)),
            ),
            eligible_chart_types=(ChartType.LINE, ChartType.BAR, ChartType.TABLE),
        )
        answer_text = "US 近 3 天投放花费从 1200.5 增长至 1800.25，点击达到 515。"
        turn_result = AgentTurnResult(
            trace_id=tid,
            session_id=sid,
            status="ok",
            answer_text=answer_text,
            charts=(chart_payload,),
            sql_logs=(sql_payload,),
            grounding_passed=True,
            active_obj_ids=(obj_id,),
            data_objects=(meta,),
            prompt_tokens=40,
            completion_tokens=20,
            total_tokens=60,
        )
        yield AgentEvent(
            event_type=AgentEventType.SQL_EXECUTED,
            trace_id=tid,
            session_id=sid,
            step=1,
            payload=sql_payload.model_dump(mode="json"),
        )
        yield AgentEvent(
            event_type=AgentEventType.CHART_BLOCK,
            trace_id=tid,
            session_id=sid,
            step=2,
            payload=chart_payload.model_dump(mode="json"),
        )
        yield AgentEvent(
            event_type=AgentEventType.FINAL_REPORT,
            trace_id=tid,
            session_id=sid,
            step=2,
            payload={
                "status": "ok",
                "answer_text": answer_text,
                "grounding_passed": True,
                "error_code": None,
                "brake_reason": None,
                "charts_count": 1,
            },
            result=turn_result,
        )


async def _build_test_fixture(
    tmp_path: Path,
    *,
    app_env: str = "test",
    enable_dev_demo_hints: bool = False,
) -> tuple[Any, WorkbenchRuntime, _ScriptedOrchestrator, dict[str, str]]:
    parquet_store = ParquetStore(tmp_path / "parquet")
    lineage_mgr = LineageManager(engine=None)
    store: Any = FakeWorkbenchStore(
        parquet_store=parquet_store,
        lineage_manager=lineage_mgr,
    )
    settings = ApiSettings(
        app_env=app_env,  # type: ignore[arg-type]
        enable_dev_demo_hints=enable_dev_demo_hints,
        allowed_origins=("http://localhost:3000", "http://testserver"),
    )

    roles_map = await ensure_default_roles(
        store,
        table_grants_by_role={
            "admin_analyst": [
                RoleTableGrantRecord(
                    table_fqn="fact_ad_spend",
                    allowed_columns=("stat_date", "country", "spend", "clicks"),
                    pii_columns=("operator_phone",),
                    allow_all_rows=True,
                ),
                RoleTableGrantRecord(
                    table_fqn="fact_subscriptions",
                    allowed_columns=("stat_date", "country", "mrr"),
                    allow_all_rows=True,
                ),
            ],
            "growth_analyst": [
                RoleTableGrantRecord(
                    table_fqn="fact_ad_spend",
                    allowed_columns=("stat_date", "country", "spend", "clicks"),
                    pii_columns=("operator_phone",),
                    required_rls_columns=("country",),
                    allow_all_rows=False,
                ),
            ],
        },
    )

    now = datetime.now(UTC)
    admin_user = await store.create_user(
        email="admin@example.com",
        display_name="Platform Admin",
        password_hash=hash_password(_TEST_PASS),
        dept_id="platform",
        requested_dept="platform",
        is_admin=True,
        status="active",
        approved_by="bootstrap",
        approved_at=now,
    )
    await store.set_user_roles(admin_user.id, [roles_map["admin_analyst"].role.id])
    await store.set_user_rls_scopes(
        admin_user.id,
        [RlsScopeInput(table_fqn="*", column_name="*", allow_all_rows=True)],
    )

    # Seed sample read-only audit/asset records in memory store for admin console tests.
    store.add_memory_sql_audit_log(
        SqlAuditRecord(
            id="sql_log_1",
            trace_id="trace_1",
            session_id="sess_1",
            user_id=admin_user.id,
            datasource_id="ds_doris",
            dialect="doris",
            raw_sql="SELECT stat_date, SUM(spend) FROM fact_ad_spend GROUP BY stat_date",
            rewritten_sql="SELECT stat_date, SUM(spend) FROM fact_ad_spend GROUP BY stat_date",
            accessed_tables=["fact_ad_spend"],
            rls_rewritten=False,
            decision="allowed",
            row_count=3,
            elapsed_ms=11.5,
            created_at=now,
        )
    )
    store.add_memory_sql_audit_log(
        SqlAuditRecord(
            id="sql_log_2",
            trace_id="trace_2",
            session_id="sess_2",
            user_id=admin_user.id,
            datasource_id="ds_doris",
            dialect="doris",
            raw_sql="DELETE FROM fact_ad_spend",
            rewritten_sql=None,
            accessed_tables=["fact_ad_spend"],
            rls_rewritten=False,
            decision="blocked",
            block_gate="gate1_readonly",
            block_code="WRITE_OPERATION_FORBIDDEN",
            error_message="Only SELECT queries are permitted.",
            created_at=now - timedelta(minutes=1),
        )
    )
    store.add_memory_audit_trace(
        AuditTraceRecord(
            trace_id="trace_1",
            session_id="sess_1",
            user_id=admin_user.id,
            dept_id="platform",
            request_text="查看 US 花费",
            mode="fast",
            status="ok",
            total_tokens=150,
            prompt_tokens=100,
            completion_tokens=50,
            latency_ms=420.0,
            started_at=now,
            finished_at=now,
        )
    )
    store.add_memory_semantic_table_summary(
        SemanticTableAssetSummary(
            id="tbl_ads",
            datasource_id="ds_doris",
            dialect="doris",
            table_fqn="fact_ad_spend",
            display_name="广告投放日表",
            description="每日广告投放消耗与点击明细",
            table_role="fact",
            partition_column="stat_date",
            row_count_estimate=10000,
            status="certified",
            column_count=4,
            updated_at=now,
        )
    )

    semantic_bundle = SemanticBundle(
        tables=(
            TableCatalogEntry(
                id="tbl_ads",
                datasource_id="ds_doris",
                dialect="doris",
                table_fqn="fact_ad_spend",
                display_name="广告投放日表",
                description="广告投放数据",
                status="certified",
                columns=(
                    ColumnCatalogEntry(column_name="stat_date", data_type="DATE"),
                    ColumnCatalogEntry(column_name="country", data_type="VARCHAR"),
                    ColumnCatalogEntry(column_name="spend", data_type="DOUBLE"),
                ),
            ),
            TableCatalogEntry(
                id="tbl_sub",
                datasource_id="ds_doris",
                dialect="doris",
                table_fqn="fact_subscriptions",
                display_name="会员订阅表",
                description="仅管理员/订阅角色可见",
                status="certified",
                columns=(
                    ColumnCatalogEntry(column_name="stat_date", data_type="DATE"),
                    ColumnCatalogEntry(column_name="mrr", data_type="DOUBLE"),
                ),
            ),
        ),
        metrics=(
            SemanticMetric(
                name="ad_spend",
                display_name="广告花费",
                description="广告投放总花费",
                additivity=Additivity.ADDITIVE,
                unit="USD",
                routes=(MetricRoute(table_fqn="fact_ad_spend", expression="SUM(spend)"),),
                status="certified",
            ),
            SemanticMetric(
                name="subscription_mrr",
                display_name="会员 MRR",
                description="订阅月经常性收入",
                additivity=Additivity.SEMI_ADDITIVE,
                unit="USD",
                routes=(MetricRoute(table_fqn="fact_subscriptions", expression="SUM(mrr)"),),
                status="certified",
            ),
        ),
    )

    orch = _ScriptedOrchestrator(
        parquet_store=parquet_store,
        lineage_manager=lineage_mgr,
    )
    demo_hints = (
        DemoAccountHint(
            email="admin@datapilot.local",
            display_name="系统管理员",
            role_label="管理员",
            scope_summary="全量权限",
            password_hint="请使用本地演示口令",
        ),
    )
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
        orchestrator=orch,
        lineage_manager=lineage_mgr,
        semantic_store=_StubSemanticStore(semantic_bundle),
        parquet_store=parquet_store,
        demo_hints=demo_hints,
    )
    app = create_app(runtime=runtime, settings=settings)
    ids = {
        "admin_id": admin_user.id,
        "admin_role_id": roles_map["admin_analyst"].role.id,
        "growth_role_id": roles_map["growth_analyst"].role.id,
    }
    return app, runtime, orch, ids


async def test_healthz_and_demo_account_gating(tmp_path: Path) -> None:
    app_hidden, _, _, _ = await _build_test_fixture(
        tmp_path / "h", app_env="test", enable_dev_demo_hints=False
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app_hidden), base_url="http://testserver"
    ) as client:
        hz = await client.get("/healthz")
        assert hz.status_code == 200
        assert hz.json() == {"status": "ok", "service": "datapilot-api", "env": "test"}
        assert (await client.get("/api/v1/auth/demo-accounts")).json() == []

    app_prod, _, _, _ = await _build_test_fixture(
        tmp_path / "p", app_env="prod", enable_dev_demo_hints=True
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app_prod), base_url="http://testserver"
    ) as client:
        assert (await client.get("/api/v1/auth/demo-accounts")).json() == []
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert login.status_code == 200
        set_cookie = login.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie
        assert "secure" in set_cookie
        assert "samesite=lax" in set_cookie

    app_dev, _, _, _ = await _build_test_fixture(
        tmp_path / "d", app_env="dev", enable_dev_demo_hints=True
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app_dev), base_url="http://testserver"
    ) as client:
        hints = (await client.get("/api/v1/auth/demo-accounts")).json()
        assert len(hints) == 1
        assert hints[0]["email"] == "admin@datapilot.local"


async def test_auth_csrf_admin_provisioning_instant_activation_and_logout(tmp_path: Path) -> None:
    app, _, _, ids = await _build_test_fixture(tmp_path)

    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as user_client,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_client,
    ):
        # 1. CSRF failures on mutating endpoints (missing header & foreign Origin).
        no_csrf = await user_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": _TEST_PASS},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["detail"]["code"] == "CSRF_VALIDATION_FAILED"

        bad_origin = await user_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": _TEST_PASS},
            headers={**CSRF_HEADERS, "Origin": "https://evil.example.com"},
        )
        assert bad_origin.status_code == 403
        assert bad_origin.json()["detail"]["code"] == "CSRF_VALIDATION_FAILED"

        # 2. Admin logs in and provisions Alice directly (single atomic transaction).
        admin_login = await admin_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert admin_login.status_code == 200

        reg = await admin_client.post(
            "/api/v1/admin/users",
            json={
                "email": "  Alice@Example.COM ",
                "display_name": "Alice",
                "password": _TEST_PASS,
                "dept_id": "growth",
                "is_admin": False,
            },
            headers={**CSRF_HEADERS, "Origin": "http://localhost:3000"},
        )
        assert reg.status_code == 201
        reg_body = reg.json()
        assert reg_body["email"] == "alice@example.com"
        assert reg_body["status"] == "active"
        assert reg_body["is_admin"] is False
        assert reg_body["roles"] == []
        assert reg_body["rls_scopes"] == []
        assert "password" not in reg.text.lower()
        alice_id = reg_body["id"]

        # Duplicate normalized email rejected with 409.
        dup = await admin_client.post(
            "/api/v1/admin/users",
            json={
                "email": "alice@example.com",
                "display_name": "Alice 2",
                "password": _TEST_PASS,
            },
            headers=CSRF_HEADERS,
        )
        assert dup.status_code == 409
        assert dup.json()["detail"]["code"] == "EMAIL_ALREADY_EXISTS"

        # 3. Login issues HttpOnly cookie WITHOUT raw token in body.
        login = await user_client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert login.status_code == 200
        raw_cookie_token = user_client.cookies.get("dp_session")
        assert raw_cookie_token is not None and len(raw_cookie_token) >= 24
        assert raw_cookie_token not in login.text
        set_cookie_hdr = login.headers.get("set-cookie", "").lower()
        assert "httponly" in set_cookie_hdr
        assert "samesite=lax" in set_cookie_hdr

        # Zero Authorization: Bearer auth path!
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as bearer_client:
            bearer_res = await bearer_client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {raw_cookie_token}"},
            )
            assert bearer_res.status_code == 401

        # 4. Admin inspects roles and grants Alice growth_analyst + US RLS.
        roles_res = await admin_client.get("/api/v1/admin/roles")
        assert roles_res.status_code == 200
        role_keys = {r["role_key"] for r in roles_res.json()}
        assert {"admin_analyst", "growth_analyst", "subscription_analyst", "viewer"} <= role_keys

        approve = await admin_client.patch(
            f"/api/v1/admin/users/{alice_id}/permissions",
            json={
                "dept_id": "growth",
                "role_ids": [ids["growth_role_id"]],
                "rls_scopes": [
                    {
                        "table_fqn": "*",
                        "column_name": "country",
                        "op": "eq",
                        "values": ["US"],
                    }
                ],
                "is_admin": False,
            },
            headers=CSRF_HEADERS,
        )
        assert approve.status_code == 200
        approved_body = approve.json()
        assert approved_body["status"] == "active"
        assert approved_body["roles"] == ["growth_analyst"]
        assert approved_body["role_ids"] == [ids["growth_role_id"]]
        assert len(approved_body["rls_scopes"]) == 1

        # 6. Instant activation WITHOUT re-login: Alice immediately gets active UserContext!
        me_active = await user_client.get("/api/v1/auth/me")
        assert me_active.status_code == 200
        me_data = me_active.json()
        assert me_data["status"] == "active"
        assert me_data["roles"] == ["growth_analyst"]
        assert len(me_data["table_grants_summary"]) == 1
        grant = me_data["table_grants_summary"][0]
        assert grant["table_fqn"] == "fact_ad_spend"
        assert grant["row_filters"] == [{"column": "country", "op": "eq", "values": ["US"]}]
        assert grant["pii_columns"] == ["operator_phone"]

        # Catalog summary strictly intersects with Alice's table_grants (no fact_subscriptions!).
        cat = await user_client.get("/api/v1/catalog/summary")
        assert cat.status_code == 200
        cat_data = cat.json()
        assert [t["table_fqn"] for t in cat_data["tables"]] == ["fact_ad_spend"]
        assert [m["name"] for m in cat_data["metrics"]] == ["ad_spend"]
        assert len(cat_data["starter_prompts"]) >= 1

        # 7. Active non-admin blocked on ALL /api/v1/admin/* endpoints with 403 ADMIN_REQUIRED.
        for path in (
            "/api/v1/admin/users",
            "/api/v1/admin/roles",
            "/api/v1/admin/audit/sql",
            "/api/v1/admin/audit/traces",
        ):
            denied = await user_client.get(path)
            assert denied.status_code == 403
            assert denied.json()["detail"]["code"] == "ADMIN_REQUIRED"

        # 8. Admin self-lockout protection.
        self_disable = await admin_client.patch(
            f"/api/v1/admin/users/{ids['admin_id']}/status",
            json={"status": "disabled"},
            headers=CSRF_HEADERS,
        )
        assert self_disable.status_code == 403
        assert self_disable.json()["detail"]["code"] == "CANNOT_DISABLE_SELF"

        self_demote = await admin_client.patch(
            f"/api/v1/admin/users/{ids['admin_id']}/permissions",
            json={"is_admin": False},
            headers=CSRF_HEADERS,
        )
        assert self_demote.status_code == 403
        assert self_demote.json()["detail"]["code"] == "CANNOT_REMOVE_OWN_ADMIN"

        # 9. Admin audit & datasource assets never leak encrypted_password or plaintext passwords.
        sql_audit = await admin_client.get("/api/v1/admin/audit/sql?decision=blocked")
        assert sql_audit.status_code == 200
        assert sql_audit.json()["total"] == 1
        assert sql_audit.json()["items"][0]["block_code"] == "WRITE_OPERATION_FORBIDDEN"

        traces = await admin_client.get("/api/v1/admin/audit/traces?status=ok")
        assert traces.status_code == 200
        assert traces.json()["total"] == 1
        assert "spans_json" in traces.json()["items"][0]

        assert (await admin_client.get("/api/v1/admin/assets/datasources")).status_code == 404
        assert (await admin_client.get("/api/v1/admin/assets/tables")).status_code == 404

        # 10. Logout immediately revokes cookie session.
        saved_cookie = user_client.cookies.get("dp_session")
        assert saved_cookie is not None
        logout_res = await user_client.post("/api/v1/auth/logout", headers=CSRF_HEADERS)
        assert logout_res.status_code == 200

        user_client.cookies.set("dp_session", saved_cookie)
        after_logout = await user_client.get("/api/v1/auth/me")
        assert after_logout.status_code == 401
        assert after_logout.json()["detail"]["code"] == "SESSION_INVALID"

        # 11. Admin disables Alice -> login blocked with 403.
        disable_res = await admin_client.patch(
            f"/api/v1/admin/users/{alice_id}/status",
            json={"status": "disabled"},
            headers=CSRF_HEADERS,
        )
        assert disable_res.status_code == 200
        assert disable_res.json()["status"] == "disabled"

        blocked_login = await user_client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert blocked_login.status_code == 403
        assert blocked_login.json()["detail"]["code"] == "ACCOUNT_DISABLED"


async def test_sse_stream_history_snapshot_fallback_preferences_and_idor(
    tmp_path: Path,
) -> None:
    app, runtime, orch, ids = await _build_test_fixture(tmp_path)

    # Create two active non-admin analysts: User A (US) and User B (UK/DE).
    user_a = await runtime.store.create_user(
        email="us@example.com",
        display_name="US Analyst",
        password_hash=hash_password(_TEST_PASS),
        dept_id="growth",
        status="active",
    )
    await runtime.store.set_user_roles(user_a.id, [ids["growth_role_id"]])
    await runtime.store.set_user_rls_scopes(
        user_a.id,
        [RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",))],
    )

    user_b = await runtime.store.create_user(
        email="eu@example.com",
        display_name="EU Analyst",
        password_hash=hash_password(_TEST_PASS),
        dept_id="growth",
        status="active",
    )
    await runtime.store.set_user_roles(user_b.id, [ids["growth_role_id"]])
    await runtime.store.set_user_rls_scopes(
        user_b.id,
        [RlsScopeInput(table_fqn="*", column_name="country", op="in", values=("UK", "DE"))],
    )

    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client_a,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client_b,
    ):
        assert (
            await client_a.post(
                "/api/v1/auth/login",
                json={"email": "us@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200
        assert (
            await client_b.post(
                "/api/v1/auth/login",
                json={"email": "eu@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        # 1. SSE: session_ready -> sql_executed -> chart_block -> final_report -> turn_saved.
        fast_res = await client_a.post(
            "/api/v1/chat/stream",
            json={"question": "查看 US 近 3 天投放花费"},
            headers=CSRF_HEADERS,
        )
        assert fast_res.status_code == 200
        assert "text/event-stream" in fast_res.headers.get("content-type", "")
        assert "no-cache" in fast_res.headers.get("cache-control", "")
        assert fast_res.headers.get("x-accel-buffering") == "no"

        fast_events = _parse_sse_events(fast_res.text)
        event_names = [name for name, _ in fast_events]
        assert event_names == [
            "session_ready",
            "sql_executed",
            "chart_block",
            "final_report",
            "turn_saved",
        ]
        fast_session_id = fast_events[0][1]["session_id"]
        assert fast_events[0][1]["is_new"] is True
        turn_saved = fast_events[-1][1]
        fast_turn_id = turn_saved["turn_id"]
        assert turn_saved["is_report"] is True
        assert turn_saved["turn"]["token_usage"]["total_tokens"] == 60
        assert "provenance" not in turn_saved
        fast_obj_id = turn_saved["turn"]["chart_blocks"][0]["spec"]["obj_id"]

        # 2. Follow-up turn loads prior conversation history from chat_turns (no checkpointer!).
        follow_res = await client_a.post(
            "/api/v1/chat/stream",
            json={"session_id": fast_session_id, "question": "继续对比昨天"},
            headers=CSRF_HEADERS,
        )
        assert follow_res.status_code == 200
        assert orch.seen_requests[-1].history == (
            {"role": "user", "content": "查看 US 近 3 天投放花费"},
            {
                "role": "assistant",
                "content": "US 近 3 天投放花费从 1200.5 增长至 1800.25，点击达到 515。",
            },
        )

        # 3. Verify saved session and LIVE Parquet rows (is_snapshot=False).
        sess_detail = await client_a.get(f"/api/v1/sessions/{fast_session_id}")
        assert sess_detail.status_code == 200
        assert len(sess_detail.json()["turns"]) == 2
        assert sess_detail.json()["turns"][0]["id"] == fast_turn_id

        assert (await client_a.get("/api/v1/reports")).status_code == 404
        assert (await client_a.get("/api/v1/preferences")).status_code == 404

        live_rows = await client_a.get(
            f"/api/v1/objects/{fast_obj_id}/rows",
            params={"turn_id": fast_turn_id, "offset": 0, "limit": 2},
        )
        assert live_rows.status_code == 200
        live_data = live_rows.json()
        assert live_data["is_snapshot"] is False
        assert live_data["total_rows"] == 3
        assert len(live_data["rows"]) == 2

        # 4. Delete Parquet file on disk -> HTTP 410 OBJECT_EXPIRED (no snapshot fallback).
        assert runtime.parquet_store is not None
        parquet_file = Path(tmp_path / "parquet" / f"{fast_obj_id}.parquet")
        assert parquet_file.is_file()
        parquet_file.unlink()

        expired_res = await client_a.get(
            f"/api/v1/objects/{fast_obj_id}/rows",
            params={"turn_id": fast_turn_id, "offset": 0, "limit": 10},
        )
        assert expired_res.status_code == 410
        assert expired_res.json()["detail"]["code"] == "OBJECT_EXPIRED"

        # 5. Cross-user IDOR blocked strictly on sessions, objects, and stream!
        assert (await client_b.get(f"/api/v1/sessions/{fast_session_id}")).status_code == 404
        assert (
            await client_b.delete(f"/api/v1/sessions/{fast_session_id}", headers=CSRF_HEADERS)
        ).status_code == 404
        assert (
            await client_b.get(
                f"/api/v1/objects/{fast_obj_id}/rows", params={"turn_id": fast_turn_id}
            )
        ).status_code == 404
        assert (
            await client_b.post(
                "/api/v1/chat/stream",
                json={"session_id": fast_session_id, "question": "窃取会话"},
                headers=CSRF_HEADERS,
            )
        ).status_code == 404

        # 6. Owner deletes session cleanly (204).
        del_sess = await client_a.delete(
            f"/api/v1/sessions/{fast_session_id}", headers=CSRF_HEADERS
        )
        assert del_sess.status_code == 204
        assert (await client_a.get(f"/api/v1/sessions/{fast_session_id}")).status_code == 404


async def test_live_permission_update_and_resume_endpoint_404(tmp_path: Path) -> None:
    app, _, _, ids = await _build_test_fixture(tmp_path)

    async with (
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as admin_client,
        httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as user_client,
    ):
        assert (
            await admin_client.post(
                "/api/v1/auth/login",
                json={"email": "admin@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        reg_ok = await admin_client.post(
            "/api/v1/admin/users",
            json={
                "email": "bob@example.com",
                "display_name": "Bob",
                "password": _TEST_PASS,
                "dept_id": "growth",
                "role_ids": [ids["growth_role_id"]],
                "rls_scopes": [
                    {"table_fqn": "*", "column_name": "country", "op": "eq", "values": ["US"]}
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert reg_ok.status_code == 201
        bob_id = reg_ok.json()["id"]
        assert (
            await user_client.post(
                "/api/v1/auth/login",
                json={"email": "bob@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        upd = await admin_client.patch(
            f"/api/v1/admin/users/{bob_id}/permissions",
            json={
                "rls_scopes": [
                    {
                        "table_fqn": "*",
                        "column_name": "country",
                        "op": "in",
                        "values": ["UK", "DE"],
                    }
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert upd.status_code == 200
        me_after = (await user_client.get("/api/v1/auth/me")).json()
        assert me_after["table_grants_summary"][0]["row_filters"] == [
            {"column": "country", "op": "in", "values": ["DE", "UK"]}
        ]

        # /chat/resume/stream was removed with HITL checkpointer.
        resume_404 = await user_client.post(
            "/api/v1/chat/resume/stream",
            json={"session_id": "s1"},
            headers=CSRF_HEADERS,
        )
        assert resume_404.status_code == 404


async def test_public_register_setup_and_departments_removed_404(tmp_path: Path) -> None:
    app, _, _, _ = await _build_test_fixture(tmp_path)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver", headers=CSRF_HEADERS
    ) as client:
        for method, path in (
            ("POST", "/api/v1/auth/register"),
            ("POST", "/api/v1/auth/setup"),
            ("GET", "/api/v1/auth/setup-status"),
            ("GET", "/api/v1/departments"),
            ("GET", "/api/v1/admin/departments"),
        ):
            res = await client.request(method, path)
            assert res.status_code == 404, (
                f"Expected 404 for {method} {path}, got {res.status_code}"
            )


async def test_create_user_with_access_rolls_back_atomically_on_bad_rls(tmp_path: Path) -> None:
    app, runtime, _, ids = await _build_test_fixture(tmp_path)
    del app
    store = runtime.store
    from datapilot.core.errors import RecoverableToolError

    # Duplicate RLS scopes cause set_user_rls_scopes to fail -> user/roles MUST NOT persist.
    dup_scopes = [
        RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",)),
        RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("UK",)),
    ]
    with_err = False
    try:
        await store.create_user_with_access(
            email="atomic_fail@example.com",
            display_name="Atomic Fail",
            password_hash=hash_password(_TEST_PASS),
            role_ids=[ids["growth_role_id"]],
            rls_scopes=dup_scopes,
        )
    except RecoverableToolError as exc:
        with_err = exc.code == "DUPLICATE_RLS_SCOPE"
    assert with_err is True
    assert await store.get_user_by_email("atomic_fail@example.com") is None
