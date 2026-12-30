"""Offline unit tests for POST /api/v1/agent/ask and `datapilot ask` CLI."""

from __future__ import annotations

import json
import subprocess
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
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
from datapilot.llm.chat import (
    ChatResponse,
    ChatStreamChunk,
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
    VisibilityWhitelist,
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
            visibility_whitelist=VisibilityWhitelist(
                allowed_tables=(_ADS_REF,),
                allowed_columns_by_table={_ADS_REF: tuple(c.column_name for c in self._cols)},
            ),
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
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        del messages, tools, temperature, max_tokens, step_hint
        return self._responses.pop(0)

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[ChatStreamChunk]:
        del messages, tools, temperature, max_tokens
        raise NotImplementedError
        if False:
            yield ChatStreamChunk()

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
