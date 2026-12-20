"""Offline L1 unit tests for the minimal 2-node AgentOrchestrator and PromptComposer."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver

from datapilot.agent import (
    AgentEvent,
    AgentEventType,
    AgentOrchestrator,
    AgentTurnRequest,
    PromptComposer,
    ProtectedWorkingMemory,
    ToolRuntimeDeps,
)
from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.errors import FailClosedError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult
from datapilot.data.executor import DataExecutor
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage, ToolCallRequest
from datapilot.observability.audit import AuditStore
from datapilot.semantic.models import ColumnCatalogEntry, RetrievedContext, TableCatalogEntry

type StepFn = Callable[[list[dict[str, Any]]], ChatCompletionResult]


class _ScriptedLlm:
    def __init__(self, steps: Sequence[ChatCompletionResult | StepFn]) -> None:
        self._steps = list(steps)
        self.recorded_messages: list[list[dict[str, Any]]] = []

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
        norm = [m.to_openai_dict() if isinstance(m, LlmMessage) else dict(m) for m in messages]
        self.recorded_messages.append(norm)
        step = self._steps.pop(0)
        return step(norm) if callable(step) else step


class _FakeAdapter:
    @property
    def dialect(self) -> str:
        return "mysql"

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        del sql
        return CostCheckResult(allowed=True, dialect="mysql", summary="ok")

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        del sql, max_rows
        return RawQueryResult(
            columns=("stat_date", "spend"),
            rows=[{"stat_date": "2026-12-01", "spend": 120.5}],
            truncated=False,
            elapsed_ms=2.0,
        )

    async def show_create_table(self, table_fqn: str) -> str:
        return f"CREATE TABLE {table_fqn} (stat_date DATE)"


def _ads_table() -> TableCatalogEntry:
    return TableCatalogEntry(
        id="t1",
        datasource_id="default",
        dialect="mysql",
        table_fqn="analytics.ads_daily",
        table_role="fact",
        partition_column="stat_date",
        partition_format="date",
        max_partition_span_days=90,
        time_columns=("stat_date",),
        columns=(
            ColumnCatalogEntry(
                column_name="stat_date",
                data_type="date",
                logical_type=LogicalDataType.TEMPORAL,
                is_partition_key=True,
                is_time_column=True,
            ),
            ColumnCatalogEntry(
                column_name="country_code",
                data_type="varchar(8)",
                logical_type=LogicalDataType.DIMENSION,
            ),
            ColumnCatalogEntry(
                column_name="spend",
                data_type="decimal(18,2)",
                logical_type=LogicalDataType.NUMERIC,
                additivity=Additivity.ADDITIVE,
            ),
        ),
    )


class _FakeRetriever:
    async def retrieve_context(self, question: str, **_kwargs: Any) -> RetrievedContext:
        del question
        tbl = _ads_table()
        return RetrievedContext(tables=(tbl,), table_specs={tbl.table_fqn: tbl.to_guardrail_spec()})


def _tc(call_id: str, name: str, args: Mapping[str, Any]) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake",
        content="",
        tool_calls=(
            ToolCallRequest(
                id=call_id,
                name=name,
                arguments_json=json.dumps(dict(args), ensure_ascii=False),
            ),
        ),
        prompt_tokens=20,
        completion_tokens=10,
        total_tokens=30,
        latency_ms=1.0,
        finish_reason="tool_calls",
    )


def _text(content: str) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake",
        content=content,
        prompt_tokens=30,
        completion_tokens=15,
        total_tokens=45,
        latency_ms=1.0,
        finish_reason="stop",
    )


def _user_ctx() -> UserContext:
    return UserContext(
        user_id="u1",
        dept_id="growth",
        roles=frozenset({"analyst"}),
        table_grants={
            "analytics.ads_daily": TableGrant(
                allowed_columns=frozenset({"stat_date", "country_code", "spend"}),
                pii_columns=frozenset({"user_email"}),
                row_filters=(RowFilter(column="country_code", op="eq", values=("US",)),),
            )
        },
    )


def test_graph_has_exactly_two_nodes_and_no_default_checkpointer(tmp_path: Path) -> None:
    deps = ToolRuntimeDeps(
        llm_router=_ScriptedLlm([]),
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq")),
        adapters={"default": _FakeAdapter()},
    )
    orch = AgentOrchestrator(deps)
    assert orch.checkpointer is None
    user_nodes = {n for n in orch.graph.nodes if not n.startswith("__")}
    assert user_nodes == {"model", "tools"}

    # Optional checkpointer extension point still compiles and binds cleanly.
    saver = InMemorySaver()
    orch_with_ckpt = AgentOrchestrator(deps, checkpointer=saver)
    assert orch_with_ckpt.checkpointer is saver


def test_prompt_composer_produces_clean_prefix_and_history() -> None:
    composer = PromptComposer()
    composed = composer.compose(
        ProtectedWorkingMemory(visible_tables=("analytics.ads_daily",)),
        [{"role": "user", "content": "hi"}],
    )
    assert "retrieve_context" in composed.static_prefix_message["content"]
    assert "load_skill" not in composed.static_prefix_message["content"]
    assert "propose_memory" not in composed.static_prefix_message["content"]
    assert "analytics.ads_daily" in composed.working_memory_message["content"]
    assert len(composed.all_messages) == 3


async def test_run_stream_propagates_history_and_attaches_turn_result(tmp_path: Path) -> None:
    def _chart(msgs: list[dict[str, Any]]) -> ChatCompletionResult:
        obj_id = json.loads(msgs[-1]["content"])["obj_id"]
        return _tc(
            "c3",
            "render_report_block",
            {
                "obj_id": obj_id,
                "chart_type": "line",
                "title": "Spend",
                "encodings": {"x": "stat_date", "y": ["spend"]},
            },
        )

    llm = _ScriptedLlm(
        [
            _tc("c1", "retrieve_context", {"query": "ads spend"}),
            _tc(
                "c2",
                "run_warehouse_sql",
                {
                    "sql": (
                        "SELECT stat_date, SUM(spend) AS spend FROM analytics.ads_daily "
                        "WHERE stat_date = '2026-12-01' GROUP BY stat_date"
                    )
                },
            ),
            _chart,
            _text("2026-12-01 美国花费为 120.5。"),
        ]
    )
    audit = AuditStore()
    deps = ToolRuntimeDeps(
        llm_router=llm,
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq")),
        adapters={"default": _FakeAdapter()},
        audit_store=audit,
    )
    orch = AgentOrchestrator(deps)
    events: list[AgentEvent] = []
    async for ev in orch.run_stream(
        AgentTurnRequest(
            session_id="sess_1",
            question="今天花费是多少？",
            user_context=_user_ctx(),
            history=(
                {"role": "user", "content": "上一轮问题"},
                {"role": "assistant", "content": "上一轮回答"},
            ),
        ),
        trace_id="trace_abc",
    ):
        events.append(ev)

    # Prior turn history reached the very first LLM call.
    first_call_contents = [m.get("content") for m in llm.recorded_messages[0]]
    assert "上一轮问题" in first_call_contents
    assert "上一轮回答" in first_call_contents

    event_types = [ev.event_type for ev in events]
    assert AgentEventType.SQL_EXECUTED in event_types
    assert AgentEventType.CHART_BLOCK in event_types
    assert events[-1].event_type is AgentEventType.FINAL_REPORT
    assert events[-1].result is not None
    result = events[-1].result
    assert result.trace_id == "trace_abc"
    assert result.status == "ok"
    assert result.grounding_passed is True
    assert len(result.sql_logs) == 1
    assert len(result.charts) == 1
    assert len(result.data_objects) == 1
    assert result.total_tokens == 135

    # JSON serialization of terminal SSE event excludes heavy internal result object.
    assert "result" not in json.loads(events[-1].model_dump_json())

    trace = await audit.get_trace("trace_abc")
    assert trace is not None and trace.mode == "standard" and trace.total_tokens == 135


async def test_fail_closed_llm_error_emits_error_event_with_result(tmp_path: Path) -> None:
    class _FailLlm:
        async def chat(self, *_args: Any, **_kwargs: Any) -> ChatCompletionResult:
            raise FailClosedError("POLICY_BLOCKED", "Blocked by safety rule")

    deps = ToolRuntimeDeps(
        llm_router=_FailLlm(),
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq")),
    )
    orch = AgentOrchestrator(deps)
    events = [
        ev
        async for ev in orch.run_stream(
            AgentTurnRequest(session_id="s1", question="q", user_context=_user_ctx())
        )
    ]
    assert [ev.event_type for ev in events] == [
        AgentEventType.STEP_STARTED,
        AgentEventType.ERROR,
        AgentEventType.FINAL_REPORT,
    ]
    assert events[-1].event_type is AgentEventType.FINAL_REPORT
    assert events[-1].result is not None
    assert events[-1].result.status == "refused"
    assert events[-1].result.error_code == "POLICY_BLOCKED"
