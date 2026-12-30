"""Live integration test for Spec B: dual-fact-table MySQL -> Parquet -> DuckDB -> Turn-2 reuse."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import delete

from datapilot.api.app import create_app
from datapilot.api.deps import build_agent_runner, build_services, close_services
from datapilot.api.settings import ApiSettings
from datapilot.core.contracts import ChatMessage, ChatToolCall
from datapilot.db.tables import agent_sessions
from datapilot.llm.chat import (
    ChatResponse,
    ChatStreamChunk,
    ModelRouter,
    TokenUsage,
    ToolDefinition,
)
from datapilot.semantic.retriever import AccessScope

pytestmark = pytest.mark.integration

_REF_DATE = date(2026, 12, 28)
_SCOPE = AccessScope(rls_filters={"project_id": ("1", "2", "3")})


class _DynamicScriptedClient:
    """Deterministic test ChatClient whose steps can inspect prior tool results."""

    def __init__(self, handlers: Sequence[Callable[[Sequence[ChatMessage]], ChatResponse]]) -> None:
        self._handlers = list(handlers)

    @property
    def model_name(self) -> str:
        return "scripted-spec-b-it"

    @property
    def context_window(self) -> int:
        return 128_000

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        temperature: float | None = None,
        max_tokens: int | None = None,
        step_hint: int = 0,
    ) -> ChatResponse:
        del tools, temperature, max_tokens, step_hint
        handler = self._handlers.pop(0)
        return handler(messages)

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


def _tc_resp(cid: str, name: str, args: dict[str, Any]) -> ChatResponse:
    return ChatResponse(
        message=ChatMessage(
            role="assistant",
            content=None,
            tool_calls=(
                ChatToolCall(id=cid, name=name, arguments=json.dumps(args, ensure_ascii=False)),
            ),
        ),
        usage=TokenUsage(prompt_tokens=200, completion_tokens=30, total_tokens=230),
        model="scripted-spec-b-it",
    )


def _answer_from_last_tool(messages: Sequence[ChatMessage], prefix: str) -> ChatResponse:
    last_tool = next(m for m in reversed(messages) if m.role == "tool")
    payload = json.loads(last_tool.content or "{}")
    rows = payload.get("preview_display_rows") or []
    assert rows, f"Expected non-empty preview rows from tool: {payload}"
    first = rows[0]
    summary = (
        f"{prefix}：首位项目 {first['project_id']} 花费为 {first['cost_usd']}，"
        f"归因新用户数为 {first['new_users']}，单新客获客成本为 {first['cost_per_new_user']}。"
    )
    return ChatResponse(
        message=ChatMessage(role="assistant", content=summary),
        usage=TokenUsage(prompt_tokens=250, completion_tokens=40, total_tokens=290),
        model="scripted-spec-b-it",
    )


async def test_spec_b_live_dual_fact_table_duckdb_and_turn2_parquet_reuse(
    tmp_path: Path,
) -> None:
    base_settings = ApiSettings()
    settings = base_settings.model_copy(
        update={
            "parquet_dir": str(tmp_path / "pq"),
            "admin_token": "specb-it-token",
            "dev_allow_anonymous": False,
        }
    )
    services = build_services(settings, require_llm=False)
    session_id = f"specb_it_{uuid.uuid4().hex[:12]}"
    actor = "specb_tester"

    try:
        # Ensure live published investment_analysis domain exists.
        snap = await services.asset_store.get_active_release("investment_analysis")
        if snap is None:
            pytest.skip("investment_analysis active release not present in live PG")

        # Turn 1: retrieve -> 2 real MySQL fact-table queries -> DuckDB cross-table join -> answer.
        turn1_client = _DynamicScriptedClient(
            [
                lambda _m: _tc_resp(
                    "t1_ret",
                    "retrieve_context",
                    {"query": "google ads 花费 归因新用户", "domain_code": "investment_analysis"},
                ),
                lambda _m: _tc_resp(
                    "t1_wh1",
                    "run_warehouse_sql",
                    {
                        "domain_code": "investment_analysis",
                        "sql": (
                            "SELECT project_id, ROUND(SUM(cost_micros) / 1000000.0, 2) AS cost_usd "
                            "FROM tianji_bi.google_ads_ad_group_country_daily "
                            "WHERE stat_date BETWEEN '2026-06-01' AND '2026-06-07' "
                            "GROUP BY project_id ORDER BY project_id"
                        ),
                    },
                ),
                lambda _m: _tc_resp(
                    "t1_wh2",
                    "run_warehouse_sql",
                    {
                        "domain_code": "investment_analysis",
                        "sql": (
                            "SELECT project_id, SUM(new_users) AS new_users "
                            "FROM tianji_bi.ga4_ad_group_new_user "
                            "WHERE first_session_date BETWEEN '2026-06-01' AND '2026-06-07' "
                            "GROUP BY project_id ORDER BY project_id"
                        ),
                    },
                ),
                lambda _m: _tc_resp(
                    "t1_duck",
                    "run_duckdb_sql",
                    {
                        "sql": (
                            "SELECT a.project_id, a.cost_usd, b.new_users, "
                            "ROUND(a.cost_usd / NULLIF(b.new_users, 0), 4) AS cost_per_new_user "
                            "FROM obj_1 a INNER JOIN obj_2 b ON a.project_id = b.project_id "
                            "ORDER BY a.project_id"
                        ),
                        "column_labels": {"cost_per_new_user": "单新客获客成本"},
                    },
                ),
                lambda m: _answer_from_last_tool(m, "第一轮跨事实表计算完成"),
            ]
        )
        services.llm_router = ModelRouter(reasoning=turn1_client)
        runner1 = build_agent_runner(services)
        res1 = await runner1.run(
            "统计 2026-06-01 至 2026-06-07 项目 1-3 花费、归因新用户数及单新客获客成本",
            access_scope=_SCOPE,
            domain_code="investment_analysis",
            reference_date=_REF_DATE,
            session_id=session_id,
            actor=actor,
        )
        assert res1.grounding_passed is True
        assert [o.obj_id for o in res1.data_objects] == ["obj_1", "obj_2", "obj_3"]
        assert res1.data_objects[2].source_kind == "duckdb"
        assert res1.data_objects[2].parent_obj_ids == ("obj_1", "obj_2")
        assert res1.data_objects[2].lane == "yellow"
        assert all((tmp_path / "pq" / session_id / f"obj_{i}.parquet").is_file() for i in (1, 2, 3))

        # Turn 2: Fresh AgentRunner (simulating restart) reuses obj_3 Parquet with ZERO MySQL calls!
        mysql_calls = 0
        orig_open_adapter = services.warehouse_store.open_adapter

        async def _counting_open_adapter(ds_code: str) -> Any:
            nonlocal mysql_calls
            mysql_calls += 1
            return await orig_open_adapter(ds_code)

        turn2_client = _DynamicScriptedClient(
            [
                lambda _m: _tc_resp(
                    "t2_duck",
                    "run_duckdb_sql",
                    {
                        "sql": (
                            "SELECT project_id, cost_usd, new_users, cost_per_new_user "
                            "FROM obj_3 ORDER BY cost_usd DESC"
                        )
                    },
                ),
                lambda m: _answer_from_last_tool(m, "第二轮按花费倒序重排完成"),
            ]
        )
        services.llm_router = ModelRouter(reasoning=turn2_client)
        runner2 = build_agent_runner(services)
        with patch.object(
            services.warehouse_store,
            "open_adapter",
            side_effect=_counting_open_adapter,
        ):
            res2 = await runner2.run(
                "把刚才结果按花费倒序排一下",
                access_scope=_SCOPE,
                domain_code="investment_analysis",
                reference_date=_REF_DATE,
                session_id=session_id,
                actor=actor,
            )

        assert mysql_calls == 0, "Turn 2 must reuse Parquet without re-querying MySQL!"
        assert res2.grounding_passed is True
        assert [o.obj_id for o in res2.data_objects] == ["obj_4"]
        assert res2.data_objects[0].parent_obj_ids == ("obj_3",)
        assert (tmp_path / "pq" / session_id / "obj_4.parquet").is_file()

        # Verify GET /api/v1/agent/sessions/{session_id} returns both turns & full lineage.
        app = create_app(services=services)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r_owner = await client.get(
                f"/api/v1/agent/sessions/{session_id}",
                headers={"Authorization": "Bearer specb-it-token", "X-Actor": actor},
            )
            assert r_owner.status_code == 200
            body = r_owner.json()
            assert body["code"] == "OK"
            data = body["data"]
            assert data["session_id"] == session_id
            assert data["version"] == 2
            assert len(data["turns"]) == 2
            assert [o["obj_id"] for o in data["data_objects"]] == [
                "obj_1",
                "obj_2",
                "obj_3",
                "obj_4",
            ]
            assert data["data_objects"][2]["parent_obj_ids"] == ["obj_1", "obj_2"]
            assert data["data_objects"][3]["parent_obj_ids"] == ["obj_3"]
            assert all(o["is_truncated"] is False for o in data["data_objects"])
            assert all(o["invalidated_at"] is None for o in data["data_objects"])

            # Cross-actor access is forbidden.
            r_other = await client.get(
                f"/api/v1/agent/sessions/{session_id}",
                headers={"Authorization": "Bearer specb-it-token", "X-Actor": "intruder"},
            )
            assert r_other.status_code == 403
    finally:
        async with services.engine.begin() as conn:
            await conn.execute(
                delete(agent_sessions).where(agent_sessions.c.session_id == session_id)
            )
        await close_services(services)
