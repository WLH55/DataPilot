"""Offline unit tests for POST /api/v1/agent/ask and `datapilot ask` CLI."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.agent import AgentRunner, DomainSummary, InMemorySessionStore
from datapilot.api import cli as agent_cli
from datapilot.api.app import create_app
from datapilot.api.deps import ApiServices
from datapilot.api.settings import ApiSettings
from datapilot.core.contracts import (
    AgentEvent,
    ChatMessage,
    ChatToolCall,
    ColumnDisplayMeta,
    DataObjectMeta,
    SessionState,
    SessionTurnRecord,
)
from datapilot.core.errors import ConflictError
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import (
    GuardedQueryResult,
    GuardrailContext,
    ResultTranslator,
    SqlGuardrail,
)
from datapilot.data.parquet_store import LocalParquetStore
from datapilot.llm.chat import (
    ChatResponse,
    LlmError,
    ModelRouter,
    TokenUsage,
    ToolDefinition,
)
from datapilot.semantic.assets import (
    ColumnAsset,
    DomainAsset,
    MetricRoute,
    SingleMetricAsset,
    TableAsset,
)
from datapilot.semantic.join_graph import JoinPathsResult
from datapilot.semantic.proposal_store import SemanticProposalStore
from datapilot.semantic.retriever import (
    AccessScope,
    RetrievalResult,
    SemanticRetriever,
    TableDetailView,
    TableExpandResult,
)
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import WarehouseSyncStore

_ADS_REF = "mysql_main:tianji_bi.ads_daily"


class _StubAgentPorts:
    def __init__(
        self,
        *,
        rows_by_sql_substring: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._guardrail = SqlGuardrail()
        self._translator = ResultTranslator()
        self._rows_map = rows_by_sql_substring or {}
        self._domain = DomainAsset(
            code="investment_analysis",
            name="投放分析",
            description="投放分析模块",
            table_refs=[_ADS_REF],
        )
        self._table = TableAsset(
            datasource="mysql_main",
            table_fqn="tianji_bi.ads_daily",
            name="广告消耗日表",
            category="business",
            partition_column="stat_date",
        )
        self._cols = (
            ColumnAsset(table_ref=_ADS_REF, column_name="stat_date", name="统计日期"),
            ColumnAsset(
                table_ref=_ADS_REF,
                column_name="project_id",
                name="项目ID",
                rls_dimension="project_id",
            ),
            ColumnAsset(
                table_ref=_ADS_REF,
                column_name="cost_micros",
                name="微美元消耗",
                additivity="additive",
            ),
        )
        self._metric = SingleMetricAsset(
            domain_code="investment_analysis",
            code="cost",
            name="花费",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=_ADS_REF, expression="SUM(cost_micros) / 1000000.0")],
        )

    async def list_published_domains(self, access_scope: AccessScope) -> list[DomainSummary]:
        del access_scope
        return [DomainSummary(code=self._domain.code, name=self._domain.name)]

    async def retrieve_context(
        self,
        query: str,
        *,
        domain_code: str | None = None,
        access_scope: AccessScope,
    ) -> RetrievalResult:
        del query, domain_code, access_scope
        tv = TableDetailView(
            table=self._table,
            columns=self._cols,
            rls_columns=(self._cols[1],),
        )
        return RetrievalResult(
            status="ok",
            retrieval_mode="bm25_only",
            domain=self._domain,
            release_id=1,
            release_version=1,
            metrics=(self._metric,),
            tables=(tv,),
        )

    async def expand_table(
        self,
        domain_code: str,
        table_ref: str,
        *,
        access_scope: AccessScope,
    ) -> TableExpandResult:
        del domain_code, table_ref, access_scope
        raise NotImplementedError

    async def find_join_paths(
        self,
        domain_code: str,
        from_table: str,
        to_table: str,
        *,
        max_hops: int = 5,
        max_paths: int = 5,
        offset: int = 0,
        access_scope: AccessScope,
    ) -> JoinPathsResult:
        del domain_code, from_table, to_table, max_hops, max_paths, offset, access_scope
        raise NotImplementedError

    async def run_warehouse_sql(
        self,
        sql: str,
        *,
        domain_code: str,
        datasource_code: str | None = None,
        context: GuardrailContext,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        del domain_code, datasource_code, max_rows
        decision = self._guardrail.validate_and_rewrite(sql, context, dialect="mysql")
        if not decision.passed:
            return GuardedQueryResult(
                status="blocked",
                original_sql=sql,
                violations=decision.violations,
                error_message="; ".join(v.message for v in decision.violations),
            )
        rows: list[dict[str, Any]] = []
        for needle, candidate in self._rows_map.items():
            if needle in sql:
                rows = candidate
                break
        return self._translator.translate(decision, context, rows)

    async def run_duckdb_sql(
        self,
        sql: str,
        *,
        session_id: str,
        available_objects: Mapping[str, DataObjectMeta],
        context: GuardrailContext,
        access_scope_hash: str,
        column_labels: Mapping[str, str] | None = None,
        max_rows: int = 10_000,
    ) -> GuardedQueryResult:
        del session_id, available_objects, context, access_scope_hash, column_labels, max_rows
        return GuardedQueryResult(status="execution_error", original_sql=sql, error_message="stub")

    async def save_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
        rows: Sequence[Mapping[str, Any]],
        columns: Sequence[ColumnDisplayMeta],
    ) -> str | None:
        del session_id, obj_id, rows, columns
        return None

    async def read_data_object_rows(
        self,
        session_id: str,
        obj_id: str,
    ) -> list[dict[str, Any]] | None:
        del session_id, obj_id
        return None

    async def delete_data_object_parquet(
        self,
        session_id: str,
        obj_id: str,
    ) -> bool:
        del session_id, obj_id
        return False

    async def rebuild_guardrail_context(
        self,
        domain_code: str,
        visible_table_refs: Sequence[str],
        *,
        access_scope: AccessScope,
        reference_now: datetime | None = None,
    ) -> GuardrailContext:
        del visible_table_refs
        return GuardrailContext(
            access_scope=access_scope,
            domain_code=domain_code,
            reference_now=reference_now,
        )

    async def get_current_watermarks(
        self,
        table_refs: Sequence[str],
    ) -> dict[str, str | None]:
        return {ref: None for ref in table_refs}


class _ScriptedChatClient:
    def __init__(self, responses: Sequence[ChatResponse]) -> None:
        self._responses = list(responses)

    @property
    def model_name(self) -> str:
        return "scripted-llm"

    @property
    def context_window(self) -> int:
        return 64_000

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        tool_choice: Any = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        del messages, tools, tool_choice, temperature, max_tokens, step_hint
        return self._responses.pop(0)

    async def aclose(self) -> None:
        return None


def _unwrap(resp: httpx.Response) -> Any:
    body = resp.json()
    assert body["code"] == "OK"
    assert body["message"] == "ok"
    assert body["request_id"]
    assert body["request_id"] == resp.headers["X-Request-ID"]
    return body["data"]


def _make_stub_services(
    *,
    admin_token: str | None = "secret-admin-token",
    dev_allow_anonymous: bool = False,
    llm_router: ModelRouter | None = None,
    session_store: Any = None,
    parquet_store: Any = None,
) -> ApiServices:
    # Engine is never connected because tests inject fake AgentRunner / ports.
    engine = create_async_engine("postgresql+psycopg://postgres@127.0.0.1:5432/datapilot")
    settings = ApiSettings(
        env="test",
        admin_token=admin_token,
        dev_allow_anonymous=dev_allow_anonymous,
    )
    return ApiServices(
        settings=settings,
        engine=engine,
        asset_store=SemanticAssetStore(engine),
        warehouse_store=WarehouseSyncStore(engine),
        proposal_store=SemanticProposalStore(engine),
        retriever=SemanticRetriever(engine),
        executor=SafeQueryExecutor(),
        llm_router=llm_router,
        parquet_store=parquet_store,
        session_store=session_store,
        owns_engine=False,
    )


async def test_agent_ask_auth_and_unconfigured_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Unconfigured admin token -> 503 Fail-Closed
    services_no_auth = _make_stub_services(admin_token=None, dev_allow_anonymous=False)
    app_no_auth = create_app(services=services_no_auth)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_auth), base_url="http://test"
    ) as client:
        r = await client.post("/api/v1/agent/ask", json={"question": "你好"})
        assert r.status_code == 503
        assert r.json()["code"] == "SERVICE_UNAVAILABLE"
        assert r.json()["data"] is None
    await services_no_auth.engine.dispose()

    # 2. Valid token required -> 401 without token; 503 when llm_router missing; 502 on LlmError
    services = _make_stub_services(admin_token="tok-123", llm_router=None)
    app = create_app(services=services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_unauth = await client.post("/api/v1/agent/ask", json={"question": "你好"})
        assert r_unauth.status_code == 401
        assert r_unauth.json()["code"] == "UNAUTHORIZED"
        assert r_unauth.json()["data"] is None

        r_no_llm = await client.post(
            "/api/v1/agent/ask",
            json={"question": "你好"},
            headers={"Authorization": "Bearer tok-123"},
        )
        assert r_no_llm.status_code == 503
        assert r_no_llm.json()["code"] == "SERVICE_UNAVAILABLE"
        assert r_no_llm.json()["data"] is None

        class _FailingRunner:
            async def run(self, *_args: Any, **_kwargs: Any) -> Any:
                raise LlmError("upstream timeout", status_code=504, retryable=True)

        monkeypatch.setattr(
            "datapilot.api.routes.agent.build_agent_runner",
            lambda _s: _FailingRunner(),
        )
        r_llm_err = await client.post(
            "/api/v1/agent/ask",
            json={"question": "你好"},
            headers={"Authorization": "Bearer tok-123"},
        )
        assert r_llm_err.status_code == 502
        err_body = r_llm_err.json()
        assert err_body["code"] == "UPSTREAM_LLM_ERROR"
        assert err_body["data"] is None
        assert err_body["request_id"] == r_llm_err.headers["X-Request-ID"]
    await services.engine.dispose()


async def test_agent_ask_fail_closed_rls_and_explicit_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_scopes: list[AccessScope] = []
    captured_dates: list[date | None] = []

    ports = _StubAgentPorts(rows_by_sql_substring={"ads_daily": [{"cost": Decimal("500.00")}]})

    def _make_runner(responses: Sequence[ChatResponse]) -> AgentRunner:
        router = ModelRouter(reasoning=_ScriptedChatClient(responses))
        inner = AgentRunner(router=router, ports=ports)

        class _SpyRunner(AgentRunner):
            async def run(
                self,
                question: str,
                *,
                access_scope: AccessScope,
                domain_code: str | None = None,
                reference_date: date | None = None,
                session_id: str | None = None,
                actor: str = "default",
                mode: Any = "fast",
                enable_visualization: bool = True,
                force_visualization: bool = False,
                on_event: Callable[[AgentEvent], Awaitable[None] | None] | None = None,
            ) -> Any:
                captured_scopes.append(access_scope)
                captured_dates.append(reference_date)
                return await inner.run(
                    question,
                    access_scope=access_scope,
                    domain_code=domain_code,
                    reference_date=reference_date,
                    session_id=session_id,
                    actor=actor,
                    mode=mode,
                    enable_visualization=enable_visualization,
                    force_visualization=force_visualization,
                    on_event=on_event,
                )

        return _SpyRunner(router=router, ports=ports)

    # Case 1: Missing RLS fails closed at real SqlGuardrail (rls_missing_permission)
    responses_no_rls = [
        ChatResponse(
            message=ChatMessage(
                role="assistant",
                tool_calls=(
                    ChatToolCall(id="c1", name="retrieve_context", arguments='{"query":"花费"}'),
                ),
            ),
            usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
            model="scripted-llm",
        ),
        ChatResponse(
            message=ChatMessage(
                role="assistant",
                tool_calls=(
                    ChatToolCall(
                        id="c2",
                        name="run_warehouse_sql",
                        arguments=json.dumps(
                            {
                                "domain_code": "investment_analysis",
                                "sql": (
                                    "SELECT SUM(cost_micros)/1000000.0 AS cost "
                                    "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01'"
                                ),
                            }
                        ),
                    ),
                ),
            ),
            usage=TokenUsage(prompt_tokens=120, completion_tokens=15, total_tokens=135),
            model="scripted-llm",
        ),
        ChatResponse(
            message=ChatMessage(
                role="assistant",
                content="由于缺少 project_id 行权限范围，查询已被安全护栏拒绝。",
            ),
            usage=TokenUsage(prompt_tokens=150, completion_tokens=20, total_tokens=170),
            model="scripted-llm",
        ),
    ]
    services = _make_stub_services(admin_token="tok-ok")
    monkeypatch.setattr(
        "datapilot.api.routes.agent.build_agent_runner",
        lambda _s: _make_runner(responses_no_rls),
    )
    app = create_app(services=services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp1 = await client.post(
            "/api/v1/agent/ask",
            json={"question": "查 2026-06-01 花费"},
            headers={"Authorization": "Bearer tok-ok"},
        )
        assert resp1.status_code == 200
        body1 = _unwrap(resp1)
        assert body1["data_objects"] == []
        assert body1["grounding_passed"] is True
        assert captured_scopes[-1].rls_bypass is False
        assert captured_scopes[-1].can_view_confidential is False
        assert captured_scopes[-1].can_view_masked is True
        assert dict(captured_scopes[-1].rls_filters) == {}

        # Case 2: Explicit RLS + reference_date succeeds end to end
        responses_ok = [
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="c3",
                            name="retrieve_context",
                            arguments='{"query":"花费"}',
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
                model="scripted-llm",
            ),
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="c4",
                            name="run_warehouse_sql",
                            arguments=json.dumps(
                                {
                                    "domain_code": "investment_analysis",
                                    "sql": (
                                        "SELECT SUM(cost_micros)/1000000.0 AS cost "
                                        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01'"
                                    ),
                                }
                            ),
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=120, completion_tokens=15, total_tokens=135),
                model="scripted-llm",
            ),
            ChatResponse(
                message=ChatMessage(role="assistant", content="2026-06-01 花费为 $500.00。"),
                usage=TokenUsage(prompt_tokens=150, completion_tokens=20, total_tokens=170),
                model="scripted-llm",
            ),
        ]
        monkeypatch.setattr(
            "datapilot.api.routes.agent.build_agent_runner",
            lambda _s: _make_runner(responses_ok),
        )
        resp2 = await client.post(
            "/api/v1/agent/ask",
            json={
                "question": "查 2026-06-01 项目 1-3 花费",
                "rls_filters": {"project_id": ["1", "2", "3"]},
                "reference_date": "2026-12-28",
            },
            headers={"Authorization": "Bearer tok-ok"},
        )
        assert resp2.status_code == 200
        body2 = _unwrap(resp2)
        assert body2["answer"] == "2026-06-01 花费为 $500.00。"
        assert len(body2["data_objects"]) == 1
        assert captured_scopes[-1].rls_filters == {"project_id": ("1", "2", "3")}
        assert captured_dates[-1] == date(2026, 12, 28)
    await services.engine.dispose()


def test_cli_parse_rls_and_ask_invocation(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert agent_cli.parse_rls_args(["project_id=1,2,3", "country=US,JP"]) == {
        "project_id": ("1", "2", "3"),
        "country": ("US", "JP"),
    }
    with pytest.raises(ValueError, match="dim=v1,v2"):
        agent_cli.parse_rls_args(["invalid_flag"])

    recorded: dict[str, Any] = {}
    ports = _StubAgentPorts()

    class _FakeServices:
        owns_engine = False

    def _fake_build_services(_settings: Any, *, require_llm: bool = False) -> Any:
        recorded["require_llm"] = require_llm
        return _FakeServices()

    async def _fake_close_services(_services: Any) -> None:
        recorded["closed"] = True

    def _fake_build_runner(_services: Any) -> AgentRunner:
        router = ModelRouter(
            reasoning=_ScriptedChatClient(
                [
                    ChatResponse(
                        message=ChatMessage(role="assistant", content="你好，CLI 正常。"),
                        usage=TokenUsage(prompt_tokens=40, completion_tokens=10, total_tokens=50),
                        model="scripted-llm",
                    )
                ]
            )
        )
        base = AgentRunner(router=router, ports=ports)

        class _RecordingRunner(AgentRunner):
            async def run(
                self,
                question: str,
                *,
                access_scope: AccessScope,
                domain_code: str | None = None,
                reference_date: date | None = None,
                session_id: str | None = None,
                actor: str = "default",
                mode: Any = "fast",
                enable_visualization: bool = True,
                force_visualization: bool = False,
                on_event: Callable[[AgentEvent], Awaitable[None] | None] | None = None,
            ) -> Any:
                recorded["question"] = question
                recorded["scope"] = access_scope
                recorded["domain_code"] = domain_code
                recorded["reference_date"] = reference_date
                recorded["actor"] = actor
                return await base.run(
                    question,
                    access_scope=access_scope,
                    domain_code=domain_code,
                    reference_date=reference_date,
                    session_id=session_id,
                    actor=actor,
                    mode=mode,
                    enable_visualization=enable_visualization,
                    force_visualization=force_visualization,
                    on_event=on_event,
                )

        return _RecordingRunner(router=router, ports=ports)

    monkeypatch.setattr(agent_cli, "build_services", _fake_build_services)
    monkeypatch.setattr(agent_cli, "close_services", _fake_close_services)
    monkeypatch.setattr(agent_cli, "build_agent_runner", _fake_build_runner)

    rc = agent_cli.main(
        [
            "ask",
            "查花费",
            "--domain",
            "investment_analysis",
            "--rls",
            "project_id=1,2,3",
            "--reference-date",
            "2026-12-28",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["answer"] == "你好，CLI 正常。"
    assert recorded["require_llm"] is True
    assert recorded["closed"] is True
    assert recorded["domain_code"] == "investment_analysis"
    assert recorded["reference_date"] == date(2026, 12, 28)
    scope: AccessScope = recorded["scope"]
    assert scope.rls_bypass is False
    assert scope.can_view_confidential is False
    assert scope.can_view_masked is True
    assert scope.rls_filters == {"project_id": ("1", "2", "3")}

    # Invalid reference date fails with non-zero exit code
    rc_bad = agent_cli.main(["ask", "查花费", "--reference-date", "bad-date"])
    assert rc_bad == 1
    assert "YYYY-MM-DD" in capsys.readouterr().err


def test_uv_run_datapilot_ask_help() -> None:
    proc = subprocess.run(
        ["uv", "run", "datapilot", "ask", "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--rls" in proc.stdout
    assert "--rls-bypass" in proc.stdout
    assert "--reference-date" in proc.stdout
    assert "--domain" in proc.stdout
    assert "--json" in proc.stdout
    assert "--database-url" in proc.stdout


async def test_get_agent_session_endpoint_and_optimistic_lock_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mem_store = InMemorySessionStore()
    now = datetime(2026, 6, 15, 10, 0, tzinfo=UTC)
    col = ColumnDisplayMeta(
        key="cost", display_name="花费 (USD)", source_kind="metric", lane="green", unit="USD"
    )
    obj1 = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT 1",
        columns=(col,),
        row_count=2,
        lane="green",
        parquet_uri="sess_api_1/obj_1.parquet",
        created_at=now,
    )
    obj2 = DataObjectMeta(
        obj_id="obj_2",
        sql="SELECT cost FROM obj_1",
        columns=(col,),
        row_count=2,
        lane="yellow",
        parent_obj_ids=("obj_1",),
        source_kind="duckdb",
        parquet_uri="sess_api_1/obj_2.parquet",
        created_at=now,
    )
    st = SessionState(
        session_id="sess_api_1",
        actor="alice",
        domain_code="investment_analysis",
        status="completed",
        version=0,
        visible_table_refs=[_ADS_REF],
        data_objects=[obj1, obj2],
        pending_turn=SessionTurnRecord(
            turn_index=1,
            user_question="查花费",
            assistant_answer="总花费 $500.00",
            produced_obj_ids=("obj_1", "obj_2"),
            created_at=now,
        ),
    )
    await mem_store.save(st)

    services = _make_stub_services(admin_token="tok-sec", session_store=mem_store)
    app = create_app(services=services)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Auth required
        r_unauth = await client.get("/api/v1/agent/sessions/sess_api_1")
        assert r_unauth.status_code == 401

        # 2. Owner receives 200 unified envelope with lossless turns + lineage
        r_ok = await client.get(
            "/api/v1/agent/sessions/sess_api_1",
            headers={"Authorization": "Bearer tok-sec", "X-Actor": "alice"},
        )
        assert r_ok.status_code == 200
        data = _unwrap(r_ok)
        assert data["session_id"] == "sess_api_1"
        assert data["actor"] == "alice"
        assert len(data["turns"]) == 1
        assert data["turns"][0]["user_question"] == "查花费"
        assert [o["obj_id"] for o in data["data_objects"]] == ["obj_1", "obj_2"]
        assert data["data_objects"][1]["parent_obj_ids"] == ["obj_1"]

        # 3. Different actor receives 403 FORBIDDEN
        r_forbid = await client.get(
            "/api/v1/agent/sessions/sess_api_1",
            headers={"Authorization": "Bearer tok-sec", "X-Actor": "bob"},
        )
        assert r_forbid.status_code == 403
        assert r_forbid.json()["code"] == "FORBIDDEN"

        # 4. Missing session receives 404 NOT_FOUND
        r_404 = await client.get(
            "/api/v1/agent/sessions/does_not_exist",
            headers={"Authorization": "Bearer tok-sec", "X-Actor": "alice"},
        )
        assert r_404.status_code == 404
        assert r_404.json()["code"] == "NOT_FOUND"

        # 5. Optimistic lock ConflictError maps cleanly to 409 CONFLICT
        class _ConflictRunner:
            async def run(self, *_args: Any, **_kwargs: Any) -> Any:
                raise ConflictError("会话存在并发写入冲突（版本过期）")

        monkeypatch.setattr(
            "datapilot.api.routes.agent.build_agent_runner",
            lambda _s: _ConflictRunner(),
        )
        r_409 = await client.post(
            "/api/v1/agent/ask",
            json={"question": "并发写入", "session_id": "sess_api_1"},
            headers={"Authorization": "Bearer tok-sec", "X-Actor": "alice"},
        )
        assert r_409.status_code == 409
        assert r_409.json()["code"] == "CONFLICT"
    await services.engine.dispose()


def test_cli_ask_rejects_invalid_session_id_before_building_services(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_services should not be called on invalid session_id")

    monkeypatch.setattr("datapilot.api.cli.build_services", _boom)
    rc = agent_cli.main(["ask", "--session-id", "../evil", "查花费"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "非法 session_id" in captured.err


def _parse_sse_frames(raw_text: str) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    frames: list[tuple[str, dict[str, Any]]] = []
    pings = 0
    for chunk in raw_text.split("\n\n"):
        chunk = chunk.strip()
        if not chunk:
            continue
        if chunk == ": ping":
            pings += 1
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in chunk.splitlines():
            if line.startswith("event:"):
                event_name = line.removeprefix("event:").strip()
            elif line.startswith("data:"):
                data_lines.append(line.removeprefix("data:").strip())
        if event_name and data_lines:
            frames.append((event_name, json.loads("\n".join(data_lines))))
    return frames, pings


async def test_agent_ask_stream_sse_heartbeat_error_and_background_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datapilot.api.routes import agent as agent_routes

    mem_store = InMemorySessionStore()
    ports = _StubAgentPorts(rows_by_sql_substring={"ads_daily": [{"cost": Decimal("500.00")}]})
    services = _make_stub_services(admin_token="tok-sse", session_store=mem_store)
    app = create_app(services=services)

    # 1. Pre-stream validation (missing LLM -> 503 JSON, missing auth -> 401 JSON)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        r_401 = await client.post("/api/v1/agent/ask/stream", json={"question": "你好"})
        assert r_401.status_code == 401

        r_503 = await client.post(
            "/api/v1/agent/ask/stream",
            json={"question": "你好"},
            headers={"Authorization": "Bearer tok-sse"},
        )
        assert r_503.status_code == 503
        assert r_503.json()["code"] == "SERVICE_UNAVAILABLE"

        # 2. Live SSE frames + report_block + final + heartbeat (: ping)
        monkeypatch.setattr(agent_routes, "SSE_HEARTBEAT_SECONDS", 0.02)

        class _SlowChatClient(_ScriptedChatClient):
            async def complete(self, *args: Any, **kwargs: Any) -> ChatResponse:
                await asyncio.sleep(0.05)
                return await super().complete(*args, **kwargs)

        responses = [
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="s1", name="retrieve_context", arguments='{"query":"花费"}'
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
                model="scripted-llm",
            ),
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="s2",
                            name="run_warehouse_sql",
                            arguments=json.dumps(
                                {
                                    "domain_code": "investment_analysis",
                                    "sql": (
                                        "SELECT SUM(cost_micros)/1000000.0 AS cost "
                                        "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01'"
                                    ),
                                }
                            ),
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=120, completion_tokens=15, total_tokens=135),
                model="scripted-llm",
            ),
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="s3",
                            name="render_report_block",
                            arguments=json.dumps(
                                {
                                    "blocks": [
                                        {
                                            "block_id": "blk_kpi_1",
                                            "kind": "kpi",
                                            "title": "总花费",
                                            "obj_id": "obj_1",
                                            "metrics": [
                                                {
                                                    "column_key": "cost",
                                                    "label": "总花费",
                                                    "row_index": 0,
                                                }
                                            ],
                                        }
                                    ]
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=140, completion_tokens=20, total_tokens=160),
                model="scripted-llm",
            ),
            ChatResponse(
                message=ChatMessage(role="assistant", content="2026-06-01 总花费为 $500.00。"),
                usage=TokenUsage(prompt_tokens=160, completion_tokens=20, total_tokens=180),
                model="scripted-llm",
            ),
        ]
        monkeypatch.setattr(
            agent_routes,
            "build_agent_runner",
            lambda _s: AgentRunner(
                router=ModelRouter(reasoning=_SlowChatClient(responses)),
                ports=ports,
                session_store=mem_store,
            ),
        )
        r_stream = await client.post(
            "/api/v1/agent/ask/stream",
            json={
                "question": "查 2026-06-01 花费报告",
                "session_id": "sess_sse_1",
                "rls_filters": {"project_id": ["1"]},
                "enable_visualization": True,
            },
            headers={"Authorization": "Bearer tok-sse", "X-Actor": "alice"},
        )
        assert r_stream.status_code == 200
        assert "text/event-stream" in r_stream.headers["content-type"]
        assert r_stream.headers["cache-control"] == "no-cache, no-transform"
        assert r_stream.headers["x-accel-buffering"] == "no"
        frames, pings = _parse_sse_frames(r_stream.text)
        assert pings >= 1
        kinds = [name for name, _ in frames]
        assert "thinking" in kinds
        assert "tool_start" in kinds
        assert "tool_result" in kinds
        assert "report_block" in kinds
        assert kinds[-1] == "final"
        final_payload = frames[-1][1]
        assert final_payload["session_id"] == "sess_sse_1"
        assert final_payload["answer"] == "2026-06-01 总花费为 $500.00。"
        assert len(final_payload["report_blocks"]) == 1
        assert final_payload["report_blocks"][0]["block_id"] == "blk_kpi_1"
        assert len(final_payload["data_objects"]) == 1

        # 3. In-stream exception -> structured event: error
        class _ErrRunner:
            async def run(self, *_args: Any, **_kwargs: Any) -> Any:
                raise ConflictError("版本冲突")

        monkeypatch.setattr(agent_routes, "build_agent_runner", lambda _s: _ErrRunner())
        r_err = await client.post(
            "/api/v1/agent/ask/stream",
            json={"question": "冲突"},
            headers={"Authorization": "Bearer tok-sse", "X-Actor": "alice"},
        )
        assert r_err.status_code == 200
        err_frames, _ = _parse_sse_frames(r_err.text)
        assert err_frames[-1][0] == "error"
        assert err_frames[-1][1]["code"] == "CONFLICT"
        assert "版本冲突" in err_frames[-1][1]["message"]
        assert err_frames[-1][1]["request_id"]

        # 4. Unintended client disconnect still lets background task finish and commit
        done_flag = asyncio.Event()

        class _DelayedCommitRunner:
            async def run(self, *_args: Any, **kwargs: Any) -> Any:
                on_event = kwargs.get("on_event")
                if on_event is not None:
                    await on_event(AgentEvent(kind="thinking", step=1, message="思考中"))
                await asyncio.sleep(0.05)
                st = SessionState(
                    session_id="sess_bg_commit",
                    actor="alice",
                    status="completed",
                    version=0,
                    pending_turn=SessionTurnRecord(
                        turn_index=1,
                        user_question="断连测试",
                        assistant_answer="后台已完成落库",
                        created_at=datetime.now(UTC),
                    ),
                )
                await mem_store.save(st)
                done_flag.set()
                return await AgentRunner(
                    router=ModelRouter(
                        reasoning=_ScriptedChatClient(
                            [
                                ChatResponse(
                                    message=ChatMessage(role="assistant", content="后台已完成落库"),
                                    usage=TokenUsage(
                                        prompt_tokens=1, completion_tokens=1, total_tokens=2
                                    ),
                                    model="scripted-llm",
                                )
                            ]
                        )
                    ),
                    ports=ports,
                ).run("断连测试", access_scope=AccessScope(rls_bypass=True))

        monkeypatch.setattr(agent_routes, "build_agent_runner", lambda _s: _DelayedCommitRunner())
        async with client.stream(
            "POST",
            "/api/v1/agent/ask/stream",
            json={"question": "断连测试"},
            headers={"Authorization": "Bearer tok-sse", "X-Actor": "alice"},
        ) as resp_disc:
            async for line in resp_disc.aiter_lines():
                if line.startswith("event: thinking"):
                    break  # Simulate client closing connection mid-stream

        await asyncio.wait_for(done_flag.wait(), timeout=2.0)
        bg_detail = await mem_store.get_session_detail("sess_bg_commit", actor="alice")
        assert bg_detail.turns[0].assistant_answer == "后台已完成落库"
    await services.engine.dispose()


async def test_object_rows_pagination_410_and_session_report_history_routes(
    tmp_path: Path,
) -> None:
    mem_store = InMemorySessionStore()
    pq_store = LocalParquetStore(tmp_path / "pq_api")
    now = datetime.now(UTC)
    col_slot = ColumnDisplayMeta(
        key="slot",
        display_name="广告位",
        source_kind="column",
        lane="green",
        has_value_anchors=True,
        value_type="numeric",
        semantic_role="dimension",
    )
    col_cost = ColumnDisplayMeta(
        key="cost",
        display_name="花费 (USD)",
        source_kind="metric",
        lane="green",
        unit="USD",
        additivity="additive",
        value_type="numeric",
        semantic_role="measure",
    )

    # Session 1 (alice): obj_1 frozen in PG (no Parquet), obj_2 live Parquet, obj_3 expired
    pq_rows: list[dict[str, Any]] = [
        {"slot": 2, "cost": Decimal("10.00")},
        {"slot": 4, "cost": Decimal("30.00")},
        {"slot": 1, "cost": None},
    ]
    pq_store.write_rows("sess_rows_1", "obj_2", pq_rows, (col_slot, col_cost))
    obj1 = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT slot, cost FROM t",
        columns=(col_slot, col_cost),
        row_count=3,
        lane="green",
        created_at=now - timedelta(days=3),
        expires_at=now - timedelta(days=2),
    )
    obj2 = DataObjectMeta(
        obj_id="obj_2",
        sql="SELECT slot, cost FROM t2",
        columns=(col_slot, col_cost),
        row_count=3,
        lane="green",
        parquet_uri="sess_rows_1/obj_2.parquet",
        created_at=now,
        expires_at=now + timedelta(hours=24),
    )
    obj3 = DataObjectMeta(
        obj_id="obj_3",
        sql="SELECT slot, cost FROM t3",
        columns=(col_slot, col_cost),
        row_count=1,
        lane="green",
        parquet_uri="sess_rows_1/obj_3.parquet",
        created_at=now - timedelta(days=2),
        expires_at=now - timedelta(days=1),
    )
    frozen_obj1 = {
        "frozen_at": now.isoformat(),
        "columns": [
            {
                "key": "slot",
                "display_name": "广告位",
                "value_type": "numeric",
                "semantic_role": "dimension",
            },
            {
                "key": "cost",
                "display_name": "花费 (USD)",
                "unit": "USD",
                "additivity": "additive",
                "value_type": "numeric",
                "semantic_role": "measure",
            },
        ],
        "rows": [
            {"slot": 2, "cost": 100.0},
            {"slot": 4, "cost": None},
            {"slot": 1, "cost": 300.0},
        ],
        "value_labels": {"slot": {"1": "Banner", "2": "Search Top", "4": "Feed"}},
        "row_count": 3,
        "is_truncated": False,
        "lane": "green",
        "yellow_reasons": [],
        "sql": "SELECT slot, cost FROM t",
    }
    await mem_store.save(
        SessionState(
            session_id="sess_rows_1",
            actor="alice",
            domain_code="investment_analysis",
            status="completed",
            version=0,
            data_objects=[obj1, obj2, obj3],
            pending_turn=SessionTurnRecord(
                turn_index=1,
                user_question="查广告位花费报告",
                assistant_answer="报告已生成",
                produced_obj_ids=("obj_1", "obj_2", "obj_3"),
                report_blocks=(
                    {
                        "block_id": "blk_1",
                        "kind": "table",
                        "title": "广告位花费明细",
                        "obj_id": "obj_1",
                    },
                ),
                frozen_objects={"obj_1": frozen_obj1},
                created_at=now,
            ),
        )
    )
    # Bob session
    await mem_store.save(
        SessionState(
            session_id="sess_rows_bob",
            actor="bob",
            status="completed",
            version=0,
            pending_turn=SessionTurnRecord(
                turn_index=1, user_question="bob q", assistant_answer="bob a", created_at=now
            ),
        )
    )

    services = _make_stub_services(
        admin_token="tok-rows",
        session_store=mem_store,
        parquet_store=pq_store,
    )
    app = create_app(services=services)
    headers_alice = {"Authorization": "Bearer tok-rows", "X-Actor": "alice"}
    headers_bob = {"Authorization": "Bearer tok-rows", "X-Actor": "bob"}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Frozen snapshot serves even though obj_1 expired & has no Parquet; None-safe desc sort
        r_frozen = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_1/rows?offset=0&limit=2&sort_by=cost&sort_dir=desc",
            headers=headers_alice,
        )
        assert r_frozen.status_code == 200
        d_frozen = _unwrap(r_frozen)
        assert d_frozen["source"] == "frozen_snapshot"
        assert d_frozen["total_rows"] == 3
        assert [r["cost"] for r in d_frozen["rows"]] == [300.0, 100.0]
        assert d_frozen["value_labels"]["slot"]["2"] == "Search Top"

        # Page 2 gets the trailing None row
        r_frozen_p2 = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_1/rows?offset=2&limit=2&sort_by=cost&sort_dir=desc",
            headers=headers_alice,
        )
        assert _unwrap(r_frozen_p2)["rows"] == [{"slot": 4, "cost": None}]

        # 2. Live Parquet source
        r_pq = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_2/rows?sort_by=cost&sort_dir=asc",
            headers=headers_alice,
        )
        assert r_pq.status_code == 200
        d_pq = _unwrap(r_pq)
        assert d_pq["source"] == "parquet"
        assert [r["cost"] for r in d_pq["rows"]] == [10.0, 30.0, None]

        # 3. Expired non-frozen Parquet -> HTTP 410 DATA_OBJECT_EXPIRED
        r_410 = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_3/rows",
            headers=headers_alice,
        )
        assert r_410.status_code == 410
        assert r_410.json()["code"] == "DATA_OBJECT_EXPIRED"

        # 4. Cross-actor 403 & unknown object 404
        r_403 = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_1/rows",
            headers=headers_bob,
        )
        assert r_403.status_code == 403
        r_404 = await client.get(
            "/api/v1/agent/sessions/sess_rows_1/objects/obj_99/rows",
            headers=headers_alice,
        )
        assert r_404.status_code == 404

        # 5. GET /sessions and GET /reports enforce actor isolation
        r_sess = await client.get("/api/v1/agent/sessions", headers=headers_alice)
        d_sess = _unwrap(r_sess)
        assert d_sess["total"] == 1
        assert d_sess["items"][0]["session_id"] == "sess_rows_1"
        assert d_sess["items"][0]["has_reports"] is True

        r_rep = await client.get("/api/v1/agent/reports", headers=headers_alice)
        d_rep = _unwrap(r_rep)
        assert d_rep["total"] == 1
        assert d_rep["items"][0]["title"] == "广告位花费明细"
        assert d_rep["items"][0]["block_kinds"] == ["table"]

        # 6. DELETE /sessions/{sid} enforces ownership and removes local Parquet directory
        r_del_forbid = await client.delete(
            "/api/v1/agent/sessions/sess_rows_1", headers=headers_bob
        )
        assert r_del_forbid.status_code == 403
        assert pq_store.exists("sess_rows_1", "obj_2") is True

        r_del = await client.delete("/api/v1/agent/sessions/sess_rows_1", headers=headers_alice)
        assert r_del.status_code == 200
        assert _unwrap(r_del)["deleted"] is True
        assert pq_store.exists("sess_rows_1", "obj_2") is False
        assert await mem_store.load("sess_rows_1") is None
    await services.engine.dispose()


async def test_agent_stream_deep_waiting_user_cancel_ask_and_judge_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec D API: SSE streams waiting_user + judge_start/judge_result + cancel-ask ownership."""
    from datapilot.api.routes import agent as agent_routes

    mem_store = InMemorySessionStore()
    pq_store = LocalParquetStore(tmp_path / "pq_spec_d_api")
    ports = _StubAgentPorts(rows_by_sql_substring={"ads_daily": [{"cost": Decimal("500.00")}]})
    services = _make_stub_services(
        admin_token="tok-spec-d",
        session_store=mem_store,
        parquet_store=pq_store,
    )
    app = create_app(services=services)
    headers_alice = {"Authorization": "Bearer tok-spec-d", "X-Actor": "alice"}
    headers_bob = {"Authorization": "Bearer tok-spec-d", "X-Actor": "bob"}

    pause_client = _ScriptedChatClient(
        [
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="ask_api_1",
                            name="ask_user",
                            arguments=json.dumps(
                                {
                                    "question": "确认分析大纲？",
                                    "outline": ["1. 看趋势", "2. 拆渠道"],
                                    "options": ["确认开始"],
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=60, completion_tokens=20, total_tokens=80),
                model="deep-llm",
            )
        ]
    )
    resume_client = _ScriptedChatClient(
        [
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="r_api_1",
                            name="retrieve_context",
                            arguments='{"query":"花费"}',
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=80, completion_tokens=15, total_tokens=95),
                model="deep-llm",
            ),
            ChatResponse(
                message=ChatMessage(role="assistant", content="深度分析完成，当前数据充足。"),
                usage=TokenUsage(prompt_tokens=90, completion_tokens=20, total_tokens=110),
                model="deep-llm",
            ),
        ]
    )
    judge_client = _ScriptedChatClient(
        [
            ChatResponse(
                message=ChatMessage(
                    role="assistant",
                    tool_calls=(
                        ChatToolCall(
                            id="j_api_1",
                            name="submit_judge_verdict",
                            arguments=json.dumps(
                                {
                                    "verdict": "pass",
                                    "summary": "独立审稿通过",
                                    "issues": [],
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    ),
                ),
                usage=TokenUsage(prompt_tokens=70, completion_tokens=18, total_tokens=88),
                model="judge-llm",
            )
        ]
    )

    active_router: list[ModelRouter] = [ModelRouter(reasoning=pause_client, judge=judge_client)]

    def _build_runner(_svc: Any) -> AgentRunner:
        return AgentRunner(
            router=active_router[0],
            ports=ports,
            session_store=mem_store,
        )

    monkeypatch.setattr(agent_routes, "build_agent_runner", _build_runner)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        # 1. Deep ask_user -> SSE emits waiting_user (no final) & GET /sessions exposes pending_ask
        r_pause = await client.post(
            "/api/v1/agent/ask/stream",
            json={
                "question": "深度分析 6 月美区 ROAS 下滑",
                "session_id": "sess_api_deep_1",
                "mode": "deep",
                "rls_filters": {"project_id": ["1"]},
            },
            headers=headers_alice,
        )
        assert r_pause.status_code == 200
        frames_p, _ = _parse_sse_frames(r_pause.text)
        kinds_p = [k for k, _ in frames_p]
        assert kinds_p[-1] == "waiting_user"
        assert "final" not in kinds_p
        assert "data" not in frames_p[-1][1]
        assert frames_p[-1][1]["pending_ask"]["tool_call_id"] == "ask_api_1"

        r_detail = await client.get("/api/v1/agent/sessions/sess_api_deep_1", headers=headers_alice)
        d_detail = _unwrap(r_detail)
        assert d_detail["status"] == "waiting_user"
        assert d_detail["pending_ask"]["question"] == "确认分析大纲？"

        # 2. Resume stream -> emits judge_start, judge_result, and final with judge_review
        active_router[0] = ModelRouter(reasoning=resume_client, judge=judge_client)
        r_resume = await client.post(
            "/api/v1/agent/ask/stream",
            json={
                "question": "确认开始",
                "session_id": "sess_api_deep_1",
                "mode": "deep",
                "rls_filters": {"project_id": ["1"]},
            },
            headers=headers_alice,
        )
        assert r_resume.status_code == 200
        frames_r, _ = _parse_sse_frames(r_resume.text)
        kinds_r = [k for k, _ in frames_r]
        assert "judge_start" in kinds_r
        assert "judge_result" in kinds_r
        judge_frame = next(p for k, p in frames_r if k == "judge_result")
        assert "data" not in judge_frame
        assert judge_frame["judge_review"]["status"] == "pass"
        assert kinds_r[-1] == "final"
        assert frames_r[-1][1]["judge_review"]["status"] == "pass"

        # 3. Cancel-ask endpoint enforces actor ownership and clears pending_ask
        pause_client2 = _ScriptedChatClient(
            [
                ChatResponse(
                    message=ChatMessage(
                        role="assistant",
                        tool_calls=(
                            ChatToolCall(
                                id="ask_api_2",
                                name="ask_user",
                                arguments='{"question":"是否继续？"}',
                            ),
                        ),
                    ),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
                    model="deep-llm",
                )
            ]
        )
        active_router[0] = ModelRouter(reasoning=pause_client2, judge=judge_client)
        await client.post(
            "/api/v1/agent/ask",
            json={
                "question": "深度分析",
                "session_id": "sess_api_cancel",
                "mode": "deep",
                "rls_filters": {"project_id": ["1"]},
            },
            headers=headers_alice,
        )
        # Decouple cancel-ask from LLM config: must succeed even when llm_router is None
        services.llm_router = None

        def _forbid_runner_build(_svc: Any) -> Any:
            raise AssertionError("cancel-ask must not call build_agent_runner")

        monkeypatch.setattr(agent_routes, "build_agent_runner", _forbid_runner_build)
        r_forbid = await client.post(
            "/api/v1/agent/sessions/sess_api_cancel/cancel-ask",
            headers=headers_bob,
        )
        assert r_forbid.status_code == 403
        r_cancel = await client.post(
            "/api/v1/agent/sessions/sess_api_cancel/cancel-ask",
            headers=headers_alice,
        )
        assert r_cancel.status_code == 200
        assert _unwrap(r_cancel)["status"] == "active"
        r_detail2 = await client.get(
            "/api/v1/agent/sessions/sess_api_cancel", headers=headers_alice
        )
        assert _unwrap(r_detail2)["pending_ask"] is None
    await services.engine.dispose()
