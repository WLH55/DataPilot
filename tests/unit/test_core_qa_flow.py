"""Offline L1 safety-net tests for the end-to-end DataPilot core Q&A flow."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from httpx import ASGITransport

from datapilot.agent import AgentOrchestrator, ToolRuntimeDeps
from datapilot.api import (
    ApiSettings,
    LocalPasswordAuthProvider,
    RlsScopeInput,
    RoleTableGrantRecord,
    WorkbenchRuntime,
    create_app,
    hash_password,
)
from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult
from datapilot.data.executor import DataExecutor
from datapilot.data.guardrails.models import TableGuardrailSpec
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage, ToolCallRequest
from datapilot.memory.lineage import LineageManager
from datapilot.observability import AuditStore, setup_telemetry
from datapilot.semantic.models import (
    ColumnCatalogEntry,
    RetrievedContext,
    SemanticBundle,
    TableCatalogEntry,
)
from tests.unit.fake_store import FakeWorkbenchStore

CSRF_HEADERS: dict[str, str] = {"X-Requested-With": "DataPilot"}
_TEST_PASS = "CoreQaFlow_TestPass_2026!"
_TABLE_FQN = "analytics.ads_daily"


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


def _llm_text(content: str, *, role: ModelRole = ModelRole.REASONING) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=role,
        model=f"fake-{role.value}",
        content=content,
        prompt_tokens=60,
        completion_tokens=20,
        total_tokens=80,
        latency_ms=5.0,
        finish_reason="stop",
    )


def _llm_tool_call(call_id: str, tool_name: str, args: Mapping[str, Any]) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake-reasoning",
        content="",
        tool_calls=(
            ToolCallRequest(
                id=call_id,
                name=tool_name,
                arguments_json=json.dumps(dict(args), ensure_ascii=False),
            ),
        ),
        prompt_tokens=70,
        completion_tokens=25,
        total_tokens=95,
        latency_ms=5.0,
        finish_reason="tool_calls",
    )


type StepFn = Callable[[list[dict[str, Any]]], ChatCompletionResult]


class _ScriptedLlm:
    def __init__(self, steps: Sequence[ChatCompletionResult | StepFn]) -> None:
        self._steps = list(steps)
        self.call_count = 0

    async def chat(
        self,
        role: ModelRole,
        messages: Sequence[LlmMessage | Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        response_format: Mapping[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> ChatCompletionResult:
        del role, tools, response_format, temperature, max_tokens
        normalized = [
            msg.to_openai_dict() if isinstance(msg, LlmMessage) else dict(msg) for msg in messages
        ]
        self.call_count += 1
        if not self._steps:
            raise AssertionError(f"Unexpected extra LLM call #{self.call_count}")
        step = self._steps.pop(0)
        return step(normalized) if callable(step) else step


class _FakeWarehouseAdapter:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.executed_sqls: list[str] = []

    @property
    def dialect(self) -> str:
        return "mysql"

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        del sql
        return CostCheckResult(allowed=True, dialect="mysql", summary="ok")

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        self.executed_sqls.append(sql)
        return RawQueryResult(
            columns=("stat_date", "spend"),
            rows=list(self._rows[:max_rows]),
            truncated=False,
            elapsed_ms=4.2,
        )

    async def show_create_table(self, table_fqn: str) -> str:
        return f"CREATE TABLE {table_fqn} (stat_date DATE)"


class _FakeRetriever:
    def __init__(self, ctx: RetrievedContext) -> None:
        self._ctx = ctx

    async def retrieve_context(self, question: str, **_kwargs: Any) -> RetrievedContext:
        del question
        return self._ctx


class _FakeSemanticStore:
    def __init__(self, bundle: SemanticBundle) -> None:
        self._bundle = bundle

    async def export_bundle(self, *, datasource_id: str | None = None) -> SemanticBundle:
        del datasource_id
        return self._bundle


def _extract_last_obj_id(messages: Sequence[Mapping[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "tool":
            payload = json.loads(str(msg.get("content") or "{}"))
            obj_id = payload.get("obj_id")
            if isinstance(obj_id, str) and obj_id:
                return obj_id
    raise AssertionError("No obj_id found in preceding tool messages.")


def _sample_catalog() -> tuple[RetrievedContext, SemanticBundle]:
    table = TableCatalogEntry(
        id="tbl-ads-daily",
        datasource_id="default",
        dialect="mysql",
        table_fqn=_TABLE_FQN,
        display_name="Daily Ads",
        table_role="fact",
        primary_key=("stat_date", "country_code"),
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=90,
        time_columns=("stat_date",),
        status="certified",
        columns=(
            ColumnCatalogEntry(
                column_name="stat_date",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="country_code",
                data_type="varchar(8)",
                logical_type=LogicalDataType.DIMENSION,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="spend",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="revenue",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
                status="certified",
            ),
            ColumnCatalogEntry(
                column_name="user_email",
                data_type="varchar(128)",
                logical_type=LogicalDataType.DIMENSION,
                is_pii=True,
                status="certified",
            ),
        ),
    )
    spec = TableGuardrailSpec(
        table_fqn=_TABLE_FQN,
        table_role="fact",
        primary_key=("stat_date", "country_code"),
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=90,
        column_additivity={"spend": Additivity.ADDITIVE, "revenue": Additivity.ADDITIVE},
        time_columns=frozenset({"stat_date"}),
    )
    ctx = RetrievedContext(
        tables=(table,),
        table_specs={_TABLE_FQN: spec},
    )
    return ctx, SemanticBundle(tables=(table,))


async def _build_flow_env(
    tmp_path: Path,
    llm_steps: Sequence[ChatCompletionResult | StepFn],
    rows: list[dict[str, Any]] | None = None,
) -> tuple[httpx.AsyncClient, FakeWorkbenchStore, AuditStore, _FakeWarehouseAdapter, _ScriptedLlm]:
    settings = ApiSettings(app_env="test", parquet_dir=str(tmp_path / "pq"))
    store: Any = FakeWorkbenchStore()
    now = datetime(2026, 12, 15, 8, 0, tzinfo=UTC)
    role = await store.create_role(
        role_key="qa_analyst",
        display_name="QA Analyst",
        description="Test role",
        table_grants=[
            RoleTableGrantRecord(
                table_fqn=_TABLE_FQN,
                allowed_columns=("stat_date", "country_code", "spend", "revenue"),
                pii_columns=("user_email",),
                required_rls_columns=("country_code",),
            )
        ],
        now=now,
    )
    user = await store.create_user(
        email="qa@datapilot.local",
        display_name="QA User",
        password_hash=hash_password(_TEST_PASS),
        dept_id="growth",
        status="active",
        now=now,
    )
    await store.set_user_roles(user.id, [role.role.id], now=now)
    await store.set_user_rls_scopes(
        user.id,
        [RlsScopeInput(table_fqn=_TABLE_FQN, column_name="country_code", op="eq", values=("US",))],
        now=now,
    )

    parquet_store = ParquetStore(tmp_path / "pq")
    lineage = LineageManager()
    audit_store = AuditStore()
    adapter = _FakeWarehouseAdapter(
        rows=rows
        if rows is not None
        else [
            {"stat_date": "2026-12-01", "spend": 100.0},
            {"stat_date": "2026-12-02", "spend": 250.0},
            {"stat_date": "2026-12-03", "spend": 150.0},
        ]
    )
    llm = _ScriptedLlm(llm_steps)
    ctx, bundle = _sample_catalog()
    deps = ToolRuntimeDeps(
        llm_router=llm,
        retriever=_FakeRetriever(ctx),
        data_executor=DataExecutor(parquet_store),
        adapters={"default": adapter},
        semantic_store=_FakeSemanticStore(bundle),
        lineage_manager=lineage,
        audit_store=audit_store,
        default_datasource_id="default",
    )
    telemetry = setup_telemetry(service_name="datapilot-test")
    orchestrator = AgentOrchestrator(
        deps,
        tracer=telemetry.tracer,
        span_exporter=telemetry.exporter,
    )
    runtime = WorkbenchRuntime(
        settings=settings,
        store=store,
        auth_provider=LocalPasswordAuthProvider(store),
        orchestrator=orchestrator,
        lineage_manager=lineage,
        audit_store=audit_store,
        semantic_store=_FakeSemanticStore(bundle),
        parquet_store=parquet_store,
    )
    app = create_app(runtime=runtime, settings=settings)
    client = httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers=CSRF_HEADERS,
    )
    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": "qa@datapilot.local", "password": _TEST_PASS},
    )
    assert login_res.status_code == 200
    return client, store, audit_store, adapter, llm


async def _load_saved_turn(store: FakeWorkbenchStore, turn_saved: Mapping[str, Any]) -> Any:
    user_id = str(turn_saved["turn"]["user_id"])
    turns = await store.list_session_turns(str(turn_saved["session_id"]), user_id=user_id)
    found = next((t for t in turns if t.id == turn_saved["turn_id"]), None)
    assert found is not None
    return found


async def test_core_qa_flow_happy_path(tmp_path: Path) -> None:
    def _chart_step(messages: list[dict[str, Any]]) -> ChatCompletionResult:
        obj_id = _extract_last_obj_id(messages)
        return _llm_tool_call(
            "c3",
            "render_report_block",
            {
                "chart_type": "line",
                "title": "US Daily Spend",
                "obj_id": obj_id,
                "encodings": {"x": "stat_date", "y": ["spend"]},
            },
        )

    steps: list[ChatCompletionResult | StepFn] = [
        _llm_tool_call("c1", "retrieve_context", {"query": "ads daily spend"}),
        _llm_tool_call(
            "c2",
            "run_warehouse_sql",
            {
                "sql": (
                    f"SELECT stat_date, SUM(spend) AS spend FROM {_TABLE_FQN} "
                    "WHERE stat_date BETWEEN '2026-12-01' AND '2026-12-03' "
                    "GROUP BY stat_date"
                )
            },
        ),
        _chart_step,
        _llm_text("US 2026-12-01 花费 100.0，2026-12-02 花费 250.0，2026-12-03 花费 150.0。"),
    ]
    client, store, audit_store, adapter, _llm = await _build_flow_env(tmp_path, steps)
    try:
        res = await client.post(
            "/api/v1/chat/stream",
            json={"question": "看下近三天美国投放花费"},
        )
    finally:
        await client.aclose()
    assert res.status_code == 200
    events = _parse_sse_events(res.text)
    names = [name for name, _ in events]
    assert "sql_executed" in names
    assert "chart_block" in names
    assert "final_report" in names
    assert "turn_saved" in names

    sql_payload = next(data["payload"] for name, data in events if name == "sql_executed")
    assert sql_payload["rls_applied"] is True
    assert "US" in (sql_payload["executed_sql"] or "")
    assert sql_payload["obj_id"]
    assert sql_payload["row_count"] == 3
    assert len(adapter.executed_sqls) == 1
    assert "US" in adapter.executed_sqls[0]

    turn_saved = next(data for name, data in events if name == "turn_saved")
    saved_turn = await _load_saved_turn(store, turn_saved)
    assert saved_turn.report_markdown
    assert len(saved_turn.sql_events_json) == 1
    assert len(saved_turn.chart_blocks_json) == 1
    assert len(saved_turn.active_obj_ids_json) >= 1

    trace = await audit_store.get_trace(saved_turn.trace_id)
    assert trace is not None
    assert len(trace.spans_json) > 0
    span_names = {str(item.get("name")) for item in trace.spans_json}
    assert "agent.turn" in span_names
    assert "llm.chat" in span_names
    assert "tool.run_warehouse_sql" in span_names
    assert all(isinstance(item.get("duration_ms"), (int, float)) for item in trace.spans_json)
    sql_logs = await audit_store.list_sql_logs(saved_turn.trace_id)
    assert len(sql_logs) == 1
    assert sql_logs[0].decision == "allowed"


async def test_core_qa_flow_recoverable_sql_retry_then_success(tmp_path: Path) -> None:
    def _chart_step(messages: list[dict[str, Any]]) -> ChatCompletionResult:
        obj_id = _extract_last_obj_id(messages)
        return _llm_tool_call(
            "c4",
            "render_report_block",
            {
                "chart_type": "line",
                "title": "US Daily Spend",
                "obj_id": obj_id,
                "encodings": {"x": "stat_date", "y": ["spend"]},
            },
        )

    steps: list[ChatCompletionResult | StepFn] = [
        _llm_tool_call("c1", "retrieve_context", {"query": "ads daily spend"}),
        _llm_tool_call(
            "c2", "run_warehouse_sql", {"sql": f"SELECT stat_date, spend FROM {_TABLE_FQN}"}
        ),
        _llm_tool_call(
            "c3",
            "run_warehouse_sql",
            {
                "sql": (
                    f"SELECT stat_date, SUM(spend) AS spend FROM {_TABLE_FQN} "
                    "WHERE stat_date BETWEEN '2026-12-01' AND '2026-12-03' "
                    "GROUP BY stat_date"
                )
            },
        ),
        _chart_step,
        _llm_text("补齐分区后查询完成：2026-12-02 花费 250.0。"),
    ]
    client, store, audit_store, adapter, _llm = await _build_flow_env(tmp_path, steps)
    try:
        res = await client.post("/api/v1/chat/stream", json={"question": "查询花费趋势"})
    finally:
        await client.aclose()
    assert res.status_code == 200
    events = _parse_sse_events(res.text)
    names = [name for name, _ in events]
    assert "chart_block" in names
    assert "final_report" in names
    assert "turn_saved" in names
    assert len(adapter.executed_sqls) == 1

    turn_saved = next(data for name, data in events if name == "turn_saved")
    saved_turn = await _load_saved_turn(store, turn_saved)
    sql_logs = await audit_store.list_sql_logs(saved_turn.trace_id)
    assert [log.decision for log in sql_logs] == ["blocked", "allowed"]


async def test_core_qa_flow_consecutive_identical_call_brake(tmp_path: Path) -> None:
    steps: list[ChatCompletionResult | StepFn] = [
        _llm_tool_call("r1", "retrieve_context", {"query": "spend"}),
        _llm_tool_call("r2", "retrieve_context", {"query": "spend"}),
        _llm_tool_call("r3", "retrieve_context", {"query": "spend"}),
        _llm_tool_call("r4", "retrieve_context", {"query": "spend"}),
        _llm_text("should not be reached"),
    ]
    client, store, audit_store, _adapter, llm = await _build_flow_env(tmp_path, steps)
    try:
        res = await client.post("/api/v1/chat/stream", json={"question": "spend"})
    finally:
        await client.aclose()
    assert res.status_code == 200
    events = _parse_sse_events(res.text)
    turn_saved = next(data for name, data in events if name == "turn_saved")
    saved_turn = await _load_saved_turn(store, turn_saved)
    trace = await audit_store.get_trace(saved_turn.trace_id)
    assert trace is not None
    assert "MAX_CONSECUTIVE_REPEATS_EXCEEDED" in str(trace.metadata_json.get("brake_reason") or "")
    assert llm.call_count == 3


async def test_core_qa_flow_forbidden_column_fail_closed_refusal(tmp_path: Path) -> None:
    steps: list[ChatCompletionResult | StepFn] = [
        _llm_tool_call("c1", "retrieve_context", {"query": "user_email"}),
        _llm_tool_call(
            "c2",
            "run_warehouse_sql",
            {"sql": (f"SELECT user_email FROM {_TABLE_FQN} WHERE stat_date = '2026-12-01'")},
        ),
        _llm_text("should not retry after fail-closed refusal"),
    ]
    client, store, audit_store, adapter, llm = await _build_flow_env(tmp_path, steps)
    try:
        res = await client.post("/api/v1/chat/stream", json={"question": "导出用户邮箱"})
    finally:
        await client.aclose()
    assert res.status_code == 200
    events = _parse_sse_events(res.text)
    final_ev = next(data["payload"] for name, data in events if name == "final_report")
    assert final_ev["status"] == "refused"
    assert llm.call_count == 2
    assert adapter.executed_sqls == []

    turn_saved = next(data for name, data in events if name == "turn_saved")
    saved_turn = await _load_saved_turn(store, turn_saved)
    assert saved_turn.status == "refused"
    sql_logs = await audit_store.list_sql_logs(saved_turn.trace_id)
    assert len(sql_logs) == 1
    assert sql_logs[0].decision == "blocked"
