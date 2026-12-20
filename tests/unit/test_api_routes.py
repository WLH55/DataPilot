"""Comprehensive offline HTTP/SSE tests for all DataPilot FastAPI workbench and admin routes."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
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
    AnalysisOutline,
    AskUserDecision,
    ChartBlockPayload,
    OutlineDecision,
    SqlExecutionEventPayload,
)
from datapilot.api import (
    ApiSettings,
    DatasourceAssetSummary,
    DemoAccountHint,
    LocalPasswordAuthProvider,
    RlsScopeInput,
    RoleTableGrantRecord,
    SemanticTableAssetSummary,
    WorkbenchRuntime,
    WorkbenchStore,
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
from datapilot.core.security import UserContext
from datapilot.data.storage import ParquetStore
from datapilot.memory import LineageManager, PreferenceManager, PreferenceScope
from datapilot.observability.audit import AuditTraceRecord, SqlAuditRecord
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    MetricRoute,
    SemanticBundle,
    SemanticMetric,
    TableCatalogEntry,
)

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
    """Deterministic fake orchestrator for Fast, Deep HITL outline revise/approve, and errors."""

    def __init__(
        self,
        *,
        parquet_store: ParquetStore,
        lineage_manager: LineageManager,
        preference_manager: PreferenceManager,
    ) -> None:
        self._parquet_store = parquet_store
        self._lineage = lineage_manager
        self._prefs = preference_manager
        self.seen_requests: list[AgentTurnRequest] = []
        self.seen_resumes: list[tuple[str, Any, UserContext | None]] = []
        self._revision_count: dict[str, int] = {}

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

        if request.mode == "deep" and not request.auto_approve_outline:
            yield AgentEvent(
                event_type=AgentEventType.MODE_SELECTED,
                trace_id=tid,
                session_id=sid,
                step=0,
                payload={"requested_mode": "deep", "resolved_mode": "deep"},
            )
            outline = AnalysisOutline(
                objective=f"深度分析：{request.question}",
                planned_steps=("查询 US 投放花费趋势", "按日期拆解点击变化"),
                target_tables=("fact_ad_spend",),
                target_metrics=("ad_spend",),
                planned_charts=("line",),
                caveats=("近期数据存在归因延迟",),
            )
            yield AgentEvent(
                event_type=AgentEventType.OUTLINE_INTERRUPT,
                trace_id=tid,
                session_id=sid,
                step=0,
                payload={"kind": "outline_approval", "outline": outline.model_dump(mode="json")},
            )
            return

        obj_id = f"obj_fast_{sid[-6:]}"
        await self._materialize_sample_object(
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
        yield AgentEvent(
            event_type=AgentEventType.MODE_SELECTED,
            trace_id=tid,
            session_id=sid,
            step=0,
            payload={"requested_mode": request.mode, "resolved_mode": "fast"},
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
            event_type=AgentEventType.VERIFICATION_STATUS,
            trace_id=tid,
            session_id=sid,
            step=2,
            payload={"grounding_passed": True, "judge_status": "skipped"},
        )
        yield AgentEvent(
            event_type=AgentEventType.FINAL_REPORT,
            trace_id=tid,
            session_id=sid,
            step=2,
            payload={
                "status": "ok",
                "answer_text": "US 近 3 天投放花费从 1200.5 增长至 1800.25，点击达到 515。",
                "grounding_passed": True,
                "judge_status": "skipped",
                "risk_banner": None,
                "charts_count": 1,
            },
        )

    async def resume_stream(
        self,
        *,
        session_id: str,
        resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
        trace_id: str | None = None,
        user_context: UserContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        self.seen_resumes.append((session_id, resume_payload, user_context))
        tid = trace_id or "trace_resume"

        if isinstance(resume_payload, OutlineDecision) and resume_payload.action == "revise":
            rev = self._revision_count.get(session_id, 0) + 1
            self._revision_count[session_id] = rev
            revised = AnalysisOutline(
                objective=f"修订版分析大纲 #{rev}（{resume_payload.feedback}）",
                planned_steps=("按修订意见补充维度拆解", "输出验证报告"),
                target_tables=("fact_ad_spend",),
                target_metrics=("ad_spend",),
                planned_charts=("bar",),
                caveats=("归因延迟提醒",),
            )
            yield AgentEvent(
                event_type=AgentEventType.OUTLINE_INTERRUPT,
                trace_id=tid,
                session_id=session_id,
                step=0,
                payload={"kind": "outline_approval", "outline": revised.model_dump(mode="json")},
            )
            return

        if isinstance(resume_payload, OutlineDecision) and resume_payload.action == "cancel":
            yield AgentEvent(
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=tid,
                session_id=session_id,
                step=0,
                payload={
                    "status": "cancelled",
                    "answer_text": "已根据您的确认取消本次深度分析。",
                    "grounding_passed": False,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "charts_count": 0,
                },
            )
            return

        obj_id = f"obj_deep_{session_id[-6:]}"
        user_id = self.seen_requests[-1].user_context.user_id if self.seen_requests else "u1"
        await self._materialize_sample_object(obj_id=obj_id, session_id=session_id, user_id=user_id)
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
            elapsed_ms=22.4,
            decision="allowed",
        )
        chart_payload = ChartBlockPayload(
            spec=ChartSpec(
                chart_type=ChartType.BAR,
                obj_id=obj_id,
                title="Deep 归因分析：US 投放花费",
                encodings=ChartEncodings(x="stat_date", y=("spend",)),
            ),
            eligible_chart_types=(ChartType.BAR, ChartType.LINE, ChartType.TABLE),
        )
        yield AgentEvent(
            event_type=AgentEventType.SQL_EXECUTED,
            trace_id=tid,
            session_id=session_id,
            step=1,
            payload=sql_payload.model_dump(mode="json"),
        )
        yield AgentEvent(
            event_type=AgentEventType.CHART_BLOCK,
            trace_id=tid,
            session_id=session_id,
            step=2,
            payload=chart_payload.model_dump(mode="json"),
        )
        yield AgentEvent(
            event_type=AgentEventType.VERIFICATION_STATUS,
            trace_id=tid,
            session_id=session_id,
            step=2,
            payload={"grounding_passed": True, "judge_status": "passed"},
        )
        yield AgentEvent(
            event_type=AgentEventType.FINAL_REPORT,
            trace_id=tid,
            session_id=session_id,
            step=2,
            payload={
                "status": "ok",
                "answer_text": "# Deep 投放归因报告\n\nUS 花费最高日达到 1800.25，点击 515。",
                "grounding_passed": True,
                "judge_status": "passed",
                "risk_banner": "存在 24h 归因延迟提醒",
                "charts_count": 1,
            },
        )


async def _build_test_fixture(
    tmp_path: Path,
    *,
    app_env: str = "test",
    enable_dev_demo_hints: bool = False,
) -> tuple[Any, WorkbenchRuntime, _ScriptedOrchestrator, dict[str, str]]:
    parquet_store = ParquetStore(tmp_path / "parquet")
    lineage_mgr = LineageManager(engine=None)
    pref_mgr = PreferenceManager(engine=None)
    store = WorkbenchStore(
        engine=None,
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
    store.add_memory_datasource_summary(
        DatasourceAssetSummary(
            id="ds_doris",
            name="doris_prod_ro",
            dialect="doris",
            host="127.0.0.1",
            port=19030,
            username="ro_reader",
            database="analytics",
            created_at=now,
            updated_at=now,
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
        preference_manager=pref_mgr,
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
        preference_manager=pref_mgr,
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


async def test_auth_csrf_pending_approval_instant_activation_and_logout(tmp_path: Path) -> None:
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
            "/api/v1/auth/register",
            json={
                "email": "Alice@Example.com",
                "display_name": "Alice",
                "password": _TEST_PASS,
                "requested_dept": "growth",
                "apply_reason": "分析广告投放",
            },
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json()["detail"]["code"] == "CSRF_VALIDATION_FAILED"

        bad_origin = await user_client.post(
            "/api/v1/auth/register",
            json={
                "email": "Alice@Example.com",
                "display_name": "Alice",
                "password": _TEST_PASS,
                "requested_dept": "growth",
                "apply_reason": "分析广告投放",
            },
            headers={**CSRF_HEADERS, "Origin": "https://evil.example.com"},
        )
        assert bad_origin.status_code == 403
        assert bad_origin.json()["detail"]["code"] == "CSRF_VALIDATION_FAILED"

        # 2. Successful self-registration -> active immediately with zero grants, no password leak.
        reg = await user_client.post(
            "/api/v1/auth/register",
            json={
                "email": "  Alice@Example.COM ",
                "display_name": "Alice",
                "password": _TEST_PASS,
                "requested_dept": "growth",
                "apply_reason": "负责 US 投放数据分析",
            },
            headers={**CSRF_HEADERS, "Origin": "http://localhost:3000"},
        )
        assert reg.status_code == 201
        reg_body = reg.json()
        assert reg_body["email"] == "alice@example.com"
        assert reg_body["status"] == "active"
        assert reg_body["is_admin"] is False
        assert reg_body["roles"] == []
        assert reg_body["table_grants_summary"] == []
        assert "password" not in reg.text.lower()
        alice_id = reg_body["id"]

        # Duplicate normalized email rejected with 409.
        dup = await user_client.post(
            "/api/v1/auth/register",
            json={
                "email": "alice@example.com",
                "display_name": "Alice 2",
                "password": _TEST_PASS,
                "requested_dept": "growth",
                "apply_reason": "dup",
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

        # 4. Legacy pending_approval account can view /me, but is blocked (403 ACCOUNT_NOT_ACTIVE).
        pending_user = await app.state.runtime.store.create_user(
            email="legacy_pending@example.com",
            display_name="Legacy Pending",
            password_hash=hash_password(_TEST_PASS),
            status="pending_approval",
        )
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as pending_client:
            p_login = await pending_client.post(
                "/api/v1/auth/login",
                json={"email": "legacy_pending@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
            assert p_login.status_code == 200
            me_pending = await pending_client.get("/api/v1/auth/me")
            assert me_pending.status_code == 200
            assert me_pending.json()["status"] == "pending_approval"

            for method, path, payload in (
                ("GET", "/api/v1/sessions", None),
                ("GET", "/api/v1/reports", None),
                ("GET", "/api/v1/preferences", None),
                ("GET", "/api/v1/catalog/summary", None),
                ("POST", "/api/v1/chat/stream", {"question": "看花费", "mode": "fast"}),
                ("GET", "/api/v1/admin/users", None),
            ):
                res = await pending_client.request(
                    method,
                    path,
                    json=payload,
                    headers=CSRF_HEADERS if method == "POST" else None,
                )
                assert res.status_code == 403, (
                    f"Expected 403 on {method} {path}, got {res.status_code}"
                )
                assert res.json()["detail"]["code"] == "ACCOUNT_NOT_ACTIVE"

        # 5. Admin logs in, inspects roles/pending users, and approves Alice with US RLS.
        admin_login = await admin_client.post(
            "/api/v1/auth/login",
            json={"email": "admin@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert admin_login.status_code == 200

        pending_list = await admin_client.get("/api/v1/admin/users?status=pending_approval")
        assert pending_list.status_code == 200
        assert pending_list.json()["total"] == 1
        assert pending_list.json()["items"][0]["id"] == pending_user.id

        roles_res = await admin_client.get("/api/v1/admin/roles")
        assert roles_res.status_code == 200
        role_keys = {r["role_key"] for r in roles_res.json()}
        assert {"admin_analyst", "growth_analyst", "subscription_analyst", "viewer"} <= role_keys

        approve = await admin_client.post(
            f"/api/v1/admin/users/{alice_id}/approve",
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
            "/api/v1/admin/assets/datasources",
            "/api/v1/admin/assets/tables",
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

        self_approve_demote = await admin_client.post(
            f"/api/v1/admin/users/{ids['admin_id']}/approve",
            json={
                "dept_id": "platform",
                "role_ids": [ids["admin_role_id"]],
                "is_admin": False,
            },
            headers=CSRF_HEADERS,
        )
        assert self_approve_demote.status_code == 403
        assert self_approve_demote.json()["detail"]["code"] == "CANNOT_REMOVE_OWN_ADMIN"

        # 9. Admin audit & datasource assets never leak encrypted_password or plaintext passwords.
        sql_audit = await admin_client.get("/api/v1/admin/audit/sql?decision=blocked")
        assert sql_audit.status_code == 200
        assert sql_audit.json()["total"] == 1
        assert sql_audit.json()["items"][0]["block_code"] == "WRITE_OPERATION_FORBIDDEN"

        traces = await admin_client.get("/api/v1/admin/audit/traces?status=ok")
        assert traces.status_code == 200
        assert traces.json()["total"] == 1

        ds_res = await admin_client.get("/api/v1/admin/assets/datasources")
        assert ds_res.status_code == 200
        ds_items = ds_res.json()["items"]
        assert len(ds_items) == 1
        assert "encrypted_password" not in ds_items[0]
        assert "password" not in ds_items[0]

        tbl_res = await admin_client.get("/api/v1/admin/assets/tables?status=certified")
        assert tbl_res.status_code == 200
        assert tbl_res.json()["total"] == 1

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


async def test_fast_sse_stream_deep_hitl_resume_snapshot_fallback_and_idor(
    tmp_path: Path,
) -> None:
    app, runtime, _, ids = await _build_test_fixture(tmp_path)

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

        # 1. Fast SSE: session_ready -> sql_executed -> chart_block -> final_report -> turn_saved.
        fast_res = await client_a.post(
            "/api/v1/chat/stream",
            json={"question": "查看 US 近 3 天投放花费", "mode": "fast"},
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
            "mode_selected",
            "sql_executed",
            "chart_block",
            "verification_status",
            "final_report",
            "turn_saved",
        ]
        fast_session_id = fast_events[0][1]["session_id"]
        assert fast_events[0][1]["is_new"] is True
        turn_saved = fast_events[-1][1]
        fast_turn_id = turn_saved["turn_id"]
        assert turn_saved["is_report"] is True
        assert any(p["token"] == "1800.25" for p in turn_saved["provenance"])
        fast_obj_id = turn_saved["turn"]["chart_blocks"][0]["spec"]["obj_id"]

        # 2. Verify saved session, report, and LIVE Parquet rows (is_snapshot=False).
        sess_detail = await client_a.get(f"/api/v1/sessions/{fast_session_id}")
        assert sess_detail.status_code == 200
        assert len(sess_detail.json()["turns"]) == 1
        assert sess_detail.json()["turns"][0]["id"] == fast_turn_id

        reports_list = await client_a.get("/api/v1/reports")
        assert reports_list.status_code == 200
        assert reports_list.json()["total"] == 1
        assert reports_list.json()["items"][0]["has_snapshot"] is True

        live_rows = await client_a.get(
            f"/api/v1/objects/{fast_obj_id}/rows",
            params={"turn_id": fast_turn_id, "offset": 0, "limit": 2},
        )
        assert live_rows.status_code == 200
        live_data = live_rows.json()
        assert live_data["is_snapshot"] is False
        assert live_data["total_rows"] == 3
        assert len(live_data["rows"]) == 2

        # 3. Delete Parquet file on disk -> transparent snapshot fallback (is_snapshot=True)!
        assert runtime.parquet_store is not None
        parquet_file = Path(tmp_path / "parquet" / f"{fast_obj_id}.parquet")
        assert parquet_file.is_file()
        parquet_file.unlink()

        snap_rows = await client_a.get(
            f"/api/v1/objects/{fast_obj_id}/rows",
            params={"turn_id": fast_turn_id, "offset": 0, "limit": 10},
        )
        assert snap_rows.status_code == 200
        snap_data = snap_rows.json()
        assert snap_data["is_snapshot"] is True
        assert snap_data["snapshot_created_at"] is not None
        assert snap_data["total_rows"] == 3
        assert snap_data["rows"][-1]["spend"] == 1800.25

        # 4. Deep HITL outline_interrupt persisted -> revise -> approve -> completed & cleared!
        deep_pause = await client_a.post(
            "/api/v1/chat/stream",
            json={"question": "为什么 US 投放花费上涨？出份深度报告", "mode": "deep"},
            headers=CSRF_HEADERS,
        )
        assert deep_pause.status_code == 200
        pause_events = _parse_sse_events(deep_pause.text)
        assert [n for n, _ in pause_events] == [
            "session_ready",
            "mode_selected",
            "outline_interrupt",
        ]
        deep_session_id = pause_events[0][1]["session_id"]

        paused_detail = await client_a.get(f"/api/v1/sessions/{deep_session_id}")
        assert paused_detail.status_code == 200
        assert paused_detail.json()["status"] == "interrupted"
        assert paused_detail.json()["pending_interrupt"]["kind"] == "outline_interrupt"
        assert paused_detail.json()["pending_interrupt"]["outline"]["target_tables"] == [
            "fact_ad_spend"
        ]

        # Revise outline -> stays interrupted with updated pending_interrupt.
        revise_res = await client_a.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": deep_session_id,
                "interrupt_kind": "outline_interrupt",
                "outline_decision": {"action": "revise", "feedback": "请按日期拆解点击"},
            },
            headers=CSRF_HEADERS,
        )
        assert revise_res.status_code == 200
        revise_events = _parse_sse_events(revise_res.text)
        assert [n for n, _ in revise_events] == ["session_ready", "outline_interrupt"]
        re_detail = await client_a.get(f"/api/v1/sessions/{deep_session_id}")
        assert "修订版分析大纲 #1" in re_detail.json()["pending_interrupt"]["outline"]["objective"]

        # Approve outline -> streams report, saves turn, clears pending_interrupt.
        approve_res = await client_a.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": deep_session_id,
                "interrupt_kind": "outline_interrupt",
                "outline_decision": {"action": "approve"},
            },
            headers=CSRF_HEADERS,
        )
        assert approve_res.status_code == 200
        approve_events = _parse_sse_events(approve_res.text)
        assert [n for n, _ in approve_events] == [
            "session_ready",
            "sql_executed",
            "chart_block",
            "verification_status",
            "final_report",
            "turn_saved",
        ]
        completed_detail = await client_a.get(f"/api/v1/sessions/{deep_session_id}")
        assert completed_detail.json()["status"] == "active"
        assert completed_detail.json()["pending_interrupt"] is None
        assert len(completed_detail.json()["turns"]) == 1
        assert completed_detail.json()["turns"][0]["risk_banner"] == "存在 24h 归因延迟提醒"

        # Resuming again when no interrupt is pending returns 400 NO_PENDING_INTERRUPT.
        no_int = await client_a.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": deep_session_id,
                "outline_decision": {"action": "approve"},
            },
            headers=CSRF_HEADERS,
        )
        assert no_int.status_code == 400
        assert no_int.json()["detail"]["code"] == "NO_PENDING_INTERRUPT"

        # 5. Cross-user IDOR blocked strictly on sessions, reports, objects, and stream/resume!
        assert (await client_b.get(f"/api/v1/sessions/{fast_session_id}")).status_code == 404
        assert (
            await client_b.delete(f"/api/v1/sessions/{fast_session_id}", headers=CSRF_HEADERS)
        ).status_code == 404
        assert (await client_b.get(f"/api/v1/reports/{fast_turn_id}")).status_code == 404
        assert (
            await client_b.get(
                f"/api/v1/objects/{fast_obj_id}/rows", params={"turn_id": fast_turn_id}
            )
        ).status_code == 404
        assert (
            await client_b.post(
                "/api/v1/chat/stream",
                json={"session_id": fast_session_id, "question": "窃取会话", "mode": "fast"},
                headers=CSRF_HEADERS,
            )
        ).status_code == 404

        # 6. Preferences confirm / deactivate / delete + cross-user & dept read-only protection.
        assert runtime.preference_manager is not None
        dept_pref = await runtime.preference_manager.propose(
            PreferenceScope.DEPARTMENT,
            "growth",
            "display.currency",
            "USD",
            description="部门默认美元展示",
        )
        await runtime.preference_manager.confirm(dept_pref.id)

        user_a_pref = await runtime.preference_manager.propose(
            PreferenceScope.USER,
            user_a.id,
            "display.chart_theme",
            "compact",
            description="默认紧凑图表",
        )

        prefs_list = await client_a.get("/api/v1/preferences")
        assert prefs_list.status_code == 200
        prefs_data = prefs_list.json()
        assert [p["id"] for p in prefs_data["user_preferences"]] == [user_a_pref.id]
        assert [p["id"] for p in prefs_data["department_preferences"]] == [dept_pref.id]
        assert [r["preference_key"] for r in prefs_data["resolved"]] == ["display.currency"]

        # User B cannot confirm/deactivate/delete User A's preference.
        assert (
            await client_b.post(
                f"/api/v1/preferences/{user_a_pref.id}/confirm", headers=CSRF_HEADERS
            )
        ).status_code == 404
        # User A cannot mutate read-only department preference.
        assert (
            await client_a.post(
                f"/api/v1/preferences/{dept_pref.id}/deactivate", headers=CSRF_HEADERS
            )
        ).status_code == 404
        assert (
            await client_a.delete(f"/api/v1/preferences/{dept_pref.id}", headers=CSRF_HEADERS)
        ).status_code == 404

        # User A confirms -> deactivates -> deletes their own preference.
        confirmed = await client_a.post(
            f"/api/v1/preferences/{user_a_pref.id}/confirm", headers=CSRF_HEADERS
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["status"] == "active"

        deactivated = await client_a.post(
            f"/api/v1/preferences/{user_a_pref.id}/deactivate", headers=CSRF_HEADERS
        )
        assert deactivated.status_code == 200
        assert deactivated.json()["status"] == "dormant"

        deleted_pref = await client_a.delete(
            f"/api/v1/preferences/{user_a_pref.id}", headers=CSRF_HEADERS
        )
        assert deleted_pref.status_code == 204
        assert (await client_a.get("/api/v1/preferences")).json()["user_preferences"] == []

        # 7. Owner deletes session cleanly (204).
        del_sess = await client_a.delete(
            f"/api/v1/sessions/{fast_session_id}", headers=CSRF_HEADERS
        )
        assert del_sess.status_code == 204
        assert (await client_a.get(f"/api/v1/sessions/{fast_session_id}")).status_code == 404


async def test_ask_user_interrupt_reject_and_live_permission_update(tmp_path: Path) -> None:
    app, runtime, orch, ids = await _build_test_fixture(tmp_path)

    # Extend scripted orchestrator behavior with ask_user_interrupt on a specific keyword.
    orig_run_stream = orch.run_stream
    orig_resume_stream = orch.resume_stream

    async def _run_with_ask_user(
        request: AgentTurnRequest,
        *,
        trace_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        if "澄清" in request.question:
            tid = trace_id or "trace_ask"
            yield AgentEvent(
                event_type=AgentEventType.MODE_SELECTED,
                trace_id=tid,
                session_id=request.session_id,
                step=0,
                payload={"requested_mode": request.mode, "resolved_mode": "fast"},
            )
            yield AgentEvent(
                event_type=AgentEventType.ASK_USER_INTERRUPT,
                trace_id=tid,
                session_id=request.session_id,
                step=1,
                payload={
                    "kind": "ask_user",
                    "question": "请问按天还是按周汇总？",
                    "options": ["按天", "按周"],
                    "reason": "时间粒度未明确",
                },
            )
            return
        async for ev in orig_run_stream(request, trace_id=trace_id):
            yield ev

    async def _resume_with_ask_user(
        *,
        session_id: str,
        resume_payload: Mapping[str, Any] | OutlineDecision | AskUserDecision,
        trace_id: str | None = None,
        user_context: UserContext | None = None,
    ) -> AsyncIterator[AgentEvent]:
        if isinstance(resume_payload, AskUserDecision):
            tid = trace_id or "trace_ask_resume"
            yield AgentEvent(
                event_type=AgentEventType.FINAL_REPORT,
                trace_id=tid,
                session_id=session_id,
                step=2,
                payload={
                    "status": "cancelled" if resume_payload.cancelled else "ok",
                    "answer_text": (
                        "已取消本次澄清与分析。"
                        if resume_payload.cancelled
                        else f"已按「{resume_payload.answer}」完成汇总统计。"
                    ),
                    "grounding_passed": True,
                    "judge_status": "skipped",
                    "risk_banner": None,
                    "charts_count": 0,
                },
            )
            return
        async for ev in orig_resume_stream(
            session_id=session_id,
            resume_payload=resume_payload,
            trace_id=trace_id,
            user_context=user_context,
        ):
            yield ev

    runtime.orchestrator = type(
        "_AskUserOrch",
        (),
        {
            "run_stream": staticmethod(_run_with_ask_user),
            "resume_stream": staticmethod(_resume_with_ask_user),
        },
    )()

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

        # Register two users: reject one, approve & live-update the other.
        reg_reject = await user_client.post(
            "/api/v1/auth/register",
            json={
                "email": "rejectme@example.com",
                "display_name": "Reject Me",
                "password": _TEST_PASS,
                "requested_dept": "external",
                "apply_reason": "test",
            },
            headers=CSRF_HEADERS,
        )
        assert reg_reject.status_code == 201
        reject_id = reg_reject.json()["id"]

        # Admin cannot reject self.
        self_reject = await admin_client.post(
            f"/api/v1/admin/users/{ids['admin_id']}/reject",
            json={"reason": "self"},
            headers=CSRF_HEADERS,
        )
        assert self_reject.status_code == 403

        rejected = await admin_client.post(
            f"/api/v1/admin/users/{reject_id}/reject",
            json={"reason": "非内部成员"},
            headers=CSRF_HEADERS,
        )
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"

        # Rejected account cannot log in.
        rej_login = await user_client.post(
            "/api/v1/auth/login",
            json={"email": "rejectme@example.com", "password": _TEST_PASS},
            headers=CSRF_HEADERS,
        )
        assert rej_login.status_code == 403

        # Register active user & approve with US scope, then live-update to UK/DE.
        reg_ok = await user_client.post(
            "/api/v1/auth/register",
            json={
                "email": "bob@example.com",
                "display_name": "Bob",
                "password": _TEST_PASS,
                "requested_dept": "growth",
                "apply_reason": "分析投放",
            },
            headers=CSRF_HEADERS,
        )
        bob_id = reg_ok.json()["id"]
        await admin_client.post(
            f"/api/v1/admin/users/{bob_id}/approve",
            json={
                "dept_id": "growth",
                "role_ids": [ids["growth_role_id"]],
                "rls_scopes": [
                    {"table_fqn": "*", "column_name": "country", "op": "eq", "values": ["US"]}
                ],
            },
            headers=CSRF_HEADERS,
        )
        assert (
            await user_client.post(
                "/api/v1/auth/login",
                json={"email": "bob@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        # Live permission update without re-login!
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

        # Ask-user interrupt -> persisted -> mismatched resume 422 -> valid resume completes.
        ask_res = await user_client.post(
            "/api/v1/chat/stream",
            json={"question": "帮我澄清投放粒度", "mode": "fast"},
            headers=CSRF_HEADERS,
        )
        ask_events = _parse_sse_events(ask_res.text)
        assert [n for n, _ in ask_events] == [
            "session_ready",
            "mode_selected",
            "ask_user_interrupt",
        ]
        ask_sid = ask_events[0][1]["session_id"]

        sess = (await user_client.get(f"/api/v1/sessions/{ask_sid}")).json()
        assert sess["status"] == "interrupted"
        assert sess["pending_interrupt"]["kind"] == "ask_user_interrupt"
        assert sess["pending_interrupt"]["ask_user"]["options"] == ["按天", "按周"]

        # Mismatched decision type fails with 422.
        wrong = await user_client.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": ask_sid,
                "outline_decision": {"action": "approve"},
            },
            headers=CSRF_HEADERS,
        )
        assert wrong.status_code == 422

        resumed = await user_client.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": ask_sid,
                "interrupt_kind": "ask_user_interrupt",
                "ask_user_decision": {"answer": "按天", "cancelled": False},
            },
            headers=CSRF_HEADERS,
        )
        assert resumed.status_code == 200
        resumed_events = _parse_sse_events(resumed.text)
        assert [n for n, _ in resumed_events] == ["session_ready", "final_report", "turn_saved"]
        assert "按天" in resumed_events[-1][1]["turn"]["report_markdown"]

        sess_done = (await user_client.get(f"/api/v1/sessions/{ask_sid}")).json()
        assert sess_done["status"] == "active"
        assert sess_done["pending_interrupt"] is None


async def test_resume_passes_fresh_user_context_and_reports_avoid_n_plus_1(
    tmp_path: Path,
) -> None:
    """[H1] Resume passes live narrowed UserContext; [M2] /reports avoids N+1 get_report_turn."""
    app, runtime, orch, ids = await _build_test_fixture(tmp_path)

    analyst = await runtime.store.create_user(
        email="narrow@example.com",
        display_name="Narrow Analyst",
        password_hash=hash_password(_TEST_PASS),
        dept_id="growth",
        status="active",
    )
    await runtime.store.set_user_roles(analyst.id, [ids["growth_role_id"]])
    await runtime.store.set_user_rls_scopes(
        analyst.id,
        [RlsScopeInput(table_fqn="*", column_name="country", op="eq", values=("US",))],
    )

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
        assert (
            await user_client.post(
                "/api/v1/auth/login",
                json={"email": "narrow@example.com", "password": _TEST_PASS},
                headers=CSRF_HEADERS,
            )
        ).status_code == 200

        # 1. Start Deep turn with US scope -> pauses at outline_interrupt.
        pause_res = await user_client.post(
            "/api/v1/chat/stream",
            json={"question": "为什么投放花费上涨？出份报告", "mode": "deep"},
            headers=CSRF_HEADERS,
        )
        assert pause_res.status_code == 200
        pause_events = _parse_sse_events(pause_res.text)
        deep_sid = pause_events[0][1]["session_id"]
        assert orch.seen_requests[-1].user_context.table_grants["fact_ad_spend"].row_filters[
            0
        ].values == ("US",)

        # 2. Admin narrows analyst's RLS scope from US -> UK while turn is paused.
        narrow = await admin_client.patch(
            f"/api/v1/admin/users/{analyst.id}/permissions",
            json={
                "rls_scopes": [
                    {"table_fqn": "*", "column_name": "country", "op": "eq", "values": ["UK"]}
                ]
            },
            headers=CSRF_HEADERS,
        )
        assert narrow.status_code == 200

        # 3. Resume turn -> routes_chat.py MUST forward the freshly resolved UK UserContext!
        resume_res = await user_client.post(
            "/api/v1/chat/resume/stream",
            json={
                "session_id": deep_sid,
                "interrupt_kind": "outline_interrupt",
                "outline_decision": {"action": "approve"},
            },
            headers=CSRF_HEADERS,
        )
        assert resume_res.status_code == 200
        assert len(orch.seen_resumes) == 1
        resumed_ctx = orch.seen_resumes[0][2]
        assert resumed_ctx is not None
        assert resumed_ctx.table_grants["fact_ad_spend"].row_filters[0].values == ("UK",)

        # 4. [M2] GET /api/v1/reports returns risk_banner & has_snapshot with ZERO get_report_turn!
        async def _forbid_get_report_turn(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("GET /api/v1/reports must not call get_report_turn (N+1).")

        orig_get_report_turn = runtime.store.get_report_turn
        runtime.store.get_report_turn = _forbid_get_report_turn  # type: ignore[method-assign]
        try:
            reports_res = await user_client.get("/api/v1/reports")
        finally:
            runtime.store.get_report_turn = orig_get_report_turn  # type: ignore[method-assign]

        assert reports_res.status_code == 200
        report_items = reports_res.json()["items"]
        assert len(report_items) == 1
        assert report_items[0]["risk_banner"] == "存在 24h 归因延迟提醒"
        assert report_items[0]["has_snapshot"] is True
        assert report_items[0]["chart_count"] == 1
