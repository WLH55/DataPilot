"""Offline unit tests for history truncation and the three inline hard brakes."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from datapilot.agent import (
    BRAKE_MAX_CONSECUTIVE_REPEATS,
    BRAKE_MAX_SQL_RETRIES,
    BRAKE_MAX_STEPS,
    AgentOrchestrator,
    AgentTurnRequest,
    ToolRuntimeDeps,
    canonicalize_tool_signature,
    truncate_history_to_budget,
)
from datapilot.core.contracts import Additivity, LogicalDataType
from datapilot.core.policy import HarnessPolicy
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.adapters.base import CostCheckResult, RawQueryResult
from datapilot.data.executor import DataExecutor
from datapilot.data.storage import ParquetStore
from datapilot.llm.config import ModelRole
from datapilot.llm.router import ChatCompletionResult, LlmMessage, ToolCallRequest
from datapilot.semantic.models import ColumnCatalogEntry, RetrievedContext, TableCatalogEntry


class _ScriptedLlm:
    def __init__(self, responses: Sequence[ChatCompletionResult]) -> None:
        self._responses = list(responses)
        self.calls = 0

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
        del role, messages, tools, response_format, temperature, max_tokens
        self.calls += 1
        return self._responses.pop(0)


class _FakeAdapter:
    def __init__(self) -> None:
        self.executed: list[str] = []

    @property
    def dialect(self) -> str:
        return "mysql"

    async def ping(self) -> bool:
        return True

    async def check_cost(self, sql: str) -> CostCheckResult:
        del sql
        return CostCheckResult(allowed=True, dialect="mysql", summary="ok")

    async def execute_query(self, sql: str, *, max_rows: int = 10_000) -> RawQueryResult:
        del max_rows
        self.executed.append(sql)
        return RawQueryResult(
            columns=("stat_date", "spend"),
            rows=[{"stat_date": "2026-12-01", "spend": 10.0}],
            truncated=False,
            elapsed_ms=1.0,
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
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        latency_ms=1.0,
        finish_reason="tool_calls",
    )


def _text(content: str) -> ChatCompletionResult:
    return ChatCompletionResult(
        role=ModelRole.REASONING,
        model="fake",
        content=content,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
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
                row_filters=(RowFilter(column="country_code", op="eq", values=("US",)),),
            )
        },
    )


def test_truncate_history_drops_oldest_keeps_pairs_and_latest_user() -> None:
    protected: list[dict[str, Any]] = [{"role": "system", "content": "Fixed system instructions"}]
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "First old question " + "x" * 200},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "t", "content": "old tool output " * 20},
        {"role": "user", "content": "Latest question"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c2", "type": "function", "function": {"name": "t", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c2", "name": "t", "content": "fresh output"},
    ]
    kept, dropped = truncate_history_to_budget(protected, history, max_context_tokens=100)
    assert dropped >= 3
    assert any(m.get("content") == "Latest question" for m in kept)
    # Tool call and tool reply stay paired.
    assert kept[-2]["role"] == "assistant" and kept[-1]["role"] == "tool"
    with pytest.raises(ValueError, match="positive"):
        truncate_history_to_budget(protected, history, max_context_tokens=0)


def test_canonicalize_tool_signature_ignores_key_order_and_whitespace() -> None:
    s1 = canonicalize_tool_signature("retrieve_context", '{"b": 2, "a": 1}')
    s2 = canonicalize_tool_signature("retrieve_context", {"a": 1, "b": 2})
    assert s1 == s2


async def test_brake_max_steps_stops_loop(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        [
            _tc("1", "retrieve_context", {"query": "q1"}),
            _tc("2", "retrieve_context", {"query": "q2"}),
            _tc("3", "retrieve_context", {"query": "q3"}),
        ]
    )
    deps = ToolRuntimeDeps(
        llm_router=llm,
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq")),
        adapters={"default": _FakeAdapter()},
    )
    orch = AgentOrchestrator(deps, policy=HarnessPolicy(max_steps=2))
    res = await orch.run(AgentTurnRequest(session_id="s1", question="q", user_context=_user_ctx()))
    assert res.status == "refused"
    assert res.error_code == BRAKE_MAX_STEPS
    assert llm.calls == 2


async def test_brake_consecutive_repeats_trips_on_third_identical_call(tmp_path: Path) -> None:
    llm = _ScriptedLlm(
        [
            _tc("1", "retrieve_context", {"query": "same"}),
            _tc("2", "retrieve_context", {"query": "same"}),
            _tc("3", "retrieve_context", {"query": "same"}),
            _text("never reached"),
        ]
    )
    deps = ToolRuntimeDeps(
        llm_router=llm,
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq")),
        adapters={"default": _FakeAdapter()},
    )
    orch = AgentOrchestrator(deps)
    res = await orch.run(AgentTurnRequest(session_id="s1", question="q", user_context=_user_ctx()))
    assert res.status == "refused"
    assert res.error_code == BRAKE_MAX_CONSECUTIVE_REPEATS
    assert llm.calls == 3


async def test_brake_sql_retries_trips_at_three_consecutive_and_resets_on_success(
    tmp_path: Path,
) -> None:
    bad_sql_1 = "SELECT spend FROM analytics.ads_daily"
    bad_sql_2 = "SELECT stat_date, spend FROM analytics.ads_daily"
    bad_sql_3 = "SELECT stat_date FROM analytics.ads_daily"
    good_sql = (
        "SELECT stat_date, SUM(spend) AS spend FROM analytics.ads_daily "
        "WHERE stat_date = '2026-12-01' GROUP BY stat_date"
    )

    # Case 1: 3 consecutive recoverable SQL errors trip MAX_SQL_RETRIES_EXCEEDED.
    llm_fail = _ScriptedLlm(
        [
            _tc("r", "retrieve_context", {"query": "spend"}),
            _tc("s1", "run_warehouse_sql", {"sql": bad_sql_1}),
            _tc("s2", "run_warehouse_sql", {"sql": bad_sql_2}),
            _tc("s3", "run_warehouse_sql", {"sql": bad_sql_3}),
        ]
    )
    deps_fail = ToolRuntimeDeps(
        llm_router=llm_fail,
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq1")),
        adapters={"default": _FakeAdapter()},
    )
    res_fail = await AgentOrchestrator(deps_fail).run(
        AgentTurnRequest(session_id="s1", question="q", user_context=_user_ctx())
    )
    assert res_fail.status == "refused"
    assert res_fail.error_code == BRAKE_MAX_SQL_RETRIES

    # Case 2: 2 failures + success (resets counter!) + 2 more failures + success MUST succeed!
    # (Proves removed max_tool_errors no longer falsely kills legitimate multi-step turns.)
    llm_recover = _ScriptedLlm(
        [
            _tc("r", "retrieve_context", {"query": "spend"}),
            _tc("a1", "run_warehouse_sql", {"sql": bad_sql_1}),
            _tc("a2", "run_warehouse_sql", {"sql": bad_sql_2}),
            _tc("a_ok", "run_warehouse_sql", {"sql": good_sql}),
            _tc("b1", "run_warehouse_sql", {"sql": bad_sql_1}),
            _tc("b2", "run_warehouse_sql", {"sql": bad_sql_3}),
            _tc("b_ok", "run_warehouse_sql", {"sql": good_sql}),
            _text("查询成功，2026-12-01 花费 10.0。"),
        ]
    )
    deps_recover = ToolRuntimeDeps(
        llm_router=llm_recover,
        retriever=_FakeRetriever(),
        data_executor=DataExecutor(ParquetStore(tmp_path / "pq2")),
        adapters={"default": _FakeAdapter()},
    )
    res_recover = await AgentOrchestrator(deps_recover).run(
        AgentTurnRequest(session_id="s2", question="q", user_context=_user_ctx())
    )
    assert res_recover.status == "ok"
    assert "10.0" in res_recover.answer_text
