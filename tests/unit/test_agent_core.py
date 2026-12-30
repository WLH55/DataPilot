"""Offline unit tests for Agent core loop, tools, hard brakes, budget, and 0-Token grounding."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from datapilot.agent import (
    AgentRunner,
    DomainSummary,
    FastPolicy,
    InMemorySessionStore,
    LoopCounters,
    MaterializedDataObject,
    check_hard_brakes,
    compress_columns_for_llm,
    effective_context_limit,
    prune_old_tool_outputs,
    reconcile_dangling_tool_calls,
    truncate_rows_preview,
    truncate_tool_payload,
    verify_answer_numbers,
)
from datapilot.core.contracts import (
    ChatMessage,
    ChatToolCall,
    ColumnDisplayMeta,
    DataObjectMeta,
    SessionState,
)
from datapilot.data.guardrails import (
    GuardedQueryResult,
    GuardrailContext,
    ResultTranslator,
    SqlGuardrail,
)
from datapilot.llm.chat import (
    ChatResponse,
    ChatStreamChunk,
    ModelRouter,
    TokenUsage,
    ToolDefinition,
)
from datapilot.semantic.assets import (
    ColumnAsset,
    DomainAsset,
    JoinAsset,
    JoinCondition,
    MetricRoute,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    ValueAnchorAsset,
)
from datapilot.semantic.join_graph import JoinPathsResult, JoinPathView
from datapilot.semantic.retriever import (
    AccessScope,
    RetrievalResult,
    TableDetailView,
    TableExpandResult,
    VisibilityWhitelist,
)

TABLE_A = "mysql_main:tianji_bi.ads_daily"
TABLE_B = "mysql_main:tianji_bi.projects"
REF_DATE = date(2026, 12, 28)


class _FakeChatClient:
    def __init__(
        self,
        responses: Sequence[ChatResponse],
        *,
        model_name: str = "fake-reasoner",
        context_window: int = 128_000,
    ) -> None:
        self._responses = list(responses)
        self._model_name = model_name
        self._context_window = context_window
        self.received_messages: list[list[ChatMessage]] = []

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def context_window(self) -> int:
        return self._context_window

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
        self.received_messages.append(list(messages))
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


def _text_resp(text: str, *, prompt_tokens: int | None = 150) -> ChatResponse:
    return ChatResponse(
        message=ChatMessage(role="assistant", content=text),
        usage=TokenUsage(prompt_tokens=prompt_tokens, completion_tokens=30, total_tokens=180),
        model="fake-reasoner",
    )


def _tool_resp(
    calls: Sequence[tuple[str, str, dict[str, Any] | str]],
    *,
    prompt_tokens: int | None = 200,
) -> ChatResponse:
    tcs = tuple(
        ChatToolCall(
            id=cid,
            name=name,
            arguments=args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
        )
        for cid, name, args in calls
    )
    return ChatResponse(
        message=ChatMessage(role="assistant", content=None, tool_calls=tcs),
        usage=TokenUsage(prompt_tokens=prompt_tokens, completion_tokens=20, total_tokens=220),
        model="fake-reasoner",
    )


class _FakeAgentPorts:
    """In-memory ports backed by real SqlGuardrail + ResultTranslator for Gate-1/2/3 fidelity."""

    def __init__(
        self,
        *,
        rows_by_sql_substring: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._guardrail = SqlGuardrail()
        self._translator = ResultTranslator()
        self._rows_map = rows_by_sql_substring or {}
        self.retrieve_calls: list[str] = []
        self.expand_calls: list[str] = []
        self.sql_contexts: list[GuardrailContext] = []

        self._domain = DomainAsset(
            code="investment_analysis",
            name="投放分析",
            description="投放消耗与ROI分析",
            table_refs=[TABLE_A, TABLE_B],
        )
        self._table_a = TableAsset(
            datasource="mysql_main",
            table_fqn="tianji_bi.ads_daily",
            name="广告消耗日表",
            category="business",
            partition_column="stat_date",
        )
        self._table_b = TableAsset(
            datasource="mysql_main",
            table_fqn="tianji_bi.projects",
            name="项目维表",
            category="dictionary",
        )
        self._cols_a = (
            ColumnAsset(table_ref=TABLE_A, column_name="stat_date", name="统计日期"),
            ColumnAsset(
                table_ref=TABLE_A,
                column_name="project_id",
                name="项目ID",
                rls_dimension="project_id",
            ),
            ColumnAsset(
                table_ref=TABLE_A,
                column_name="cost_micros",
                name="微美元消耗",
                additivity="additive",
                conversion_hint="微元除以 1000000 换算为美元",
            ),
            ColumnAsset(
                table_ref=TABLE_A,
                column_name="roi_6",
                name="D6 ROI",
                additivity="non_additive",
                unit="ratio_0_1",
            ),
        )
        self._cols_b = (
            ColumnAsset(
                table_ref=TABLE_B,
                column_name="id",
                name="项目ID",
                rls_dimension="project_id",
            ),
            ColumnAsset(table_ref=TABLE_B, column_name="property_name", name="项目名称"),
            ColumnAsset(table_ref=TABLE_B, column_name="status", name="项目状态"),
        )
        self._join_ab = JoinAsset(
            scope="investment_analysis",
            left_table_ref=TABLE_A,
            right_table_ref=TABLE_B,
            on=[JoinCondition(left_column="project_id", right_column="id")],
            cardinality="many_to_one",
        )
        self._rule = RuleAsset(
            domain_code="investment_analysis",
            code="cost_micros_and_target",
            name="微元换算与默认目标",
            description="cost_micros 必须除以 1000000 换算美元；未配置项目默认 target_roi = 1.0",
            bound_table_refs=[TABLE_A],
        )
        self._metric = SingleMetricAsset(
            domain_code="investment_analysis",
            code="cost",
            name="花费",
            unit="USD",
            additivity="additive",
            routes=[MetricRoute(table_ref=TABLE_A, expression="SUM(cost_micros) / 1000000.0")],
        )

    async def list_published_domains(self, access_scope: AccessScope) -> list[DomainSummary]:
        del access_scope
        return [
            DomainSummary(
                code=self._domain.code,
                name=self._domain.name,
                description=self._domain.description,
            )
        ]

    async def retrieve_context(
        self,
        query: str,
        *,
        domain_code: str | None = None,
        access_scope: AccessScope,
    ) -> RetrievalResult:
        del domain_code, access_scope
        self.retrieve_calls.append(query)
        tv_a = TableDetailView(
            table=self._table_a,
            columns=self._cols_a,
            watermark_date="2026-12-27",
            rls_columns=(self._cols_a[1],),
        )
        return RetrievalResult(
            status="ok",
            retrieval_mode="bm25_only",
            domain=self._domain,
            release_id=1,
            release_version=1,
            metrics=(self._metric,),
            tables=(tv_a,),
            joins=(),
            rules=(self._rule,),
            visibility_whitelist=VisibilityWhitelist(
                allowed_tables=(TABLE_A,),
                allowed_columns_by_table={TABLE_A: tuple(c.column_name for c in self._cols_a)},
            ),
        )

    async def expand_table(
        self,
        domain_code: str,
        table_ref: str,
        *,
        access_scope: AccessScope,
    ) -> TableExpandResult:
        del access_scope
        self.expand_calls.append(table_ref)
        tv_b = TableDetailView(
            table=self._table_b,
            columns=self._cols_b,
            rls_columns=(self._cols_b[0],),
        )
        return TableExpandResult(
            domain_code=domain_code,
            release_version=1,
            table_view=tv_b,
            value_anchors=(
                ValueAnchorAsset(
                    table_ref=TABLE_B,
                    column_name="status",
                    raw_value="0",
                    label="在投",
                ),
            ),
            rules=(),
            direct_joins=(self._join_ab,),
            blocked_assets=(),
            visibility_whitelist=VisibilityWhitelist(
                allowed_tables=(TABLE_B,),
                allowed_columns_by_table={TABLE_B: tuple(c.column_name for c in self._cols_b)},
            ),
        )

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
        del domain_code, max_paths, access_scope
        return JoinPathsResult(
            from_table=from_table,
            to_table=to_table,
            max_hops=max_hops,
            offset=offset,
            paths=(
                JoinPathView(
                    from_table=from_table,
                    to_table=to_table,
                    tables=(from_table, to_table),
                    edges=(self._join_ab,),
                ),
            ),
            has_more=False,
        )

    async def run_warehouse_sql(
        self,
        sql: str,
        *,
        domain_code: str,
        datasource_code: str | None = None,
        context: GuardrailContext,
        max_rows: int = 500,
    ) -> GuardedQueryResult:
        del domain_code, datasource_code, max_rows
        self.sql_contexts.append(context)
        decision = self._guardrail.validate_and_rewrite(sql, context, dialect="mysql")
        if not decision.passed:
            return GuardedQueryResult(
                status="blocked",
                original_sql=sql,
                violations=decision.violations,
                error_message="; ".join(v.message for v in decision.violations),
            )
        rows: list[dict[str, Any]] = []
        for needle, candidate_rows in self._rows_map.items():
            if needle in sql:
                rows = candidate_rows
                break
        return self._translator.translate(decision, context, rows)


async def test_chitchat_zero_tools_direct_reply() -> None:
    client = _FakeChatClient([_text_resp("你好！我可以帮你查询和分析业务数据。")])
    ports = _FakeAgentPorts()
    runner = AgentRunner(router=ModelRouter(reasoning=client), ports=ports)

    result = await runner.run(
        "你好",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert result.answer == "你好！我可以帮你查询和分析业务数据。"
    assert result.steps == 1
    assert result.sql_attempts == 0
    assert result.grounding_passed is True
    assert ports.retrieve_calls == []
    # System prompt contains module summary but zero physical table names
    sys_content = client.received_messages[0][0].content or ""
    assert "investment_analysis" in sys_content
    assert "ads_daily" not in sys_content


async def test_not_in_view_blocks_unretrieved_table_and_expand_merges_both() -> None:
    client = _FakeChatClient(
        [
            # Step 1: blind-guess SQL before retrieving -> blocked table_not_in_view
            _tool_resp(
                [
                    (
                        "c1",
                        "run_warehouse_sql",
                        {
                            "domain_code": "investment_analysis",
                            "sql": (
                                "SELECT SUM(cost_micros)/1000000.0 AS cost "
                                "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01'"
                            ),
                        },
                    )
                ]
            ),
            # Step 2: retrieve_context adds Table A
            _tool_resp([("c2", "retrieve_context", {"query": "项目花费"})]),
            # Step 3: expand_table adds Table B
            _tool_resp(
                [
                    (
                        "c3",
                        "expand_table",
                        {"domain_code": "investment_analysis", "table_ref": TABLE_B},
                    )
                ]
            ),
            # Step 4: SQL joining Table A and Table B succeeds!
            _tool_resp(
                [
                    (
                        "c4",
                        "run_warehouse_sql",
                        {
                            "domain_code": "investment_analysis",
                            "sql": (
                                "SELECT p.property_name, SUM(a.cost_micros)/1000000.0 AS cost "
                                "FROM tianji_bi.ads_daily a "
                                "JOIN tianji_bi.projects p ON a.project_id = p.id "
                                "WHERE a.stat_date = '2026-06-01' "
                                "GROUP BY p.property_name"
                            ),
                        },
                    )
                ]
            ),
            # Step 5: final grounded response
            _text_resp("2026-06-01 AppAlpha 花费为 $1,200.50。"),
        ]
    )
    ports = _FakeAgentPorts(
        rows_by_sql_substring={
            "JOIN tianji_bi.projects": [{"property_name": "AppAlpha", "cost": Decimal("1200.50")}]
        }
    )
    runner = AgentRunner(router=ModelRouter(reasoning=client), ports=ports)
    result = await runner.run(
        "查 2026-06-01 各项目名称与花费",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert result.sql_attempts == 2
    assert result.sql_first_pass_ok is False
    assert result.sql_self_healed is True
    assert result.executed_sqls[0]["status"] == "blocked"
    assert "table_not_in_view" in result.executed_sqls[0]["violation_codes"]
    assert result.executed_sqls[1]["status"] == "ok"
    assert set(ports.sql_contexts[1].tables) == {TABLE_A, TABLE_B}
    assert result.grounding_passed is True
    assert len(result.data_objects) == 1
    assert result.data_objects[0].obj_id == "obj_1"


async def test_reconcile_dangling_tool_calls_preserves_sibling_results() -> None:
    dangling_history = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="check"),
        ChatMessage(
            role="assistant",
            content=None,
            tool_calls=(
                ChatToolCall(id="call_1", name="retrieve_context", arguments='{"query":"a"}'),
                ChatToolCall(id="call_2", name="expand_table", arguments='{"table_ref":"b"}'),
            ),
        ),
        ChatMessage(
            role="tool",
            tool_call_id="call_1",
            name="retrieve_context",
            content='{"ok":1}',
        ),
    ]
    reconciled = reconcile_dangling_tool_calls(dangling_history)
    assert len(reconciled) == 5
    assert reconciled[3].tool_call_id == "call_1"
    assert reconciled[3].content == '{"ok":1}'
    assert reconciled[4].role == "tool"
    assert reconciled[4].tool_call_id == "call_2"
    payload = json.loads(reconciled[4].content or "{}")
    assert payload["status"] == "interrupted"
    # Idempotent
    assert reconcile_dangling_tool_calls(reconciled) == reconciled

    # Verify runner automatically reconciles resumed session before calling LLM
    store = InMemorySessionStore()
    await store.save(SessionState(session_id="sess-dangling", messages=list(dangling_history)))
    client = _FakeChatClient([_text_resp("已恢复会话。")])
    runner = AgentRunner(
        router=ModelRouter(reasoning=client),
        ports=_FakeAgentPorts(),
        session_store=store,
    )
    res = await runner.run(
        "继续",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        session_id="sess-dangling",
        reference_date=REF_DATE,
    )
    assert res.answer == "已恢复会话。"
    sent = client.received_messages[0]
    tool_ids = [m.tool_call_id for m in sent if m.role == "tool"]
    assert tool_ids == ["call_1", "call_2"]


async def test_five_external_hard_brakes() -> None:
    policy = FastPolicy()
    assert check_hard_brakes(LoopCounters(steps=12), policy).reason == "max_steps"
    assert check_hard_brakes(LoopCounters(sql_failures=4), policy).reason == "max_sql_retries"
    assert (
        check_hard_brakes(LoopCounters(consecutive_invalid_args=3), policy).reason
        == "max_consecutive_invalid_args"
    )
    assert (
        check_hard_brakes(
            LoopCounters(call_signature_counts={'retrieve_context:{"query":"x"}': 3}),
            policy,
        ).reason
        == "max_duplicate_tool_calls"
    )
    assert (
        check_hard_brakes(LoopCounters(tool_error_counts={"expand_table": 6}), policy).reason
        == "max_tool_errors"
    )

    # End-to-end max_sql_retries brake triggers deterministic safe refusal after 4 failed SQL calls
    bad_sql_calls = [
        _tool_resp(
            [
                (
                    f"sql_{i}",
                    "run_warehouse_sql",
                    {
                        "domain_code": "investment_analysis",
                        "sql": f"SELECT {i} FROM tianji_bi.ads_daily WHERE stat_date='2026-06-01'",
                    },
                )
            ]
        )
        for i in range(1, 5)
    ]
    client = _FakeChatClient(bad_sql_calls)
    runner = AgentRunner(router=ModelRouter(reasoning=client), ports=_FakeAgentPorts())
    res = await runner.run(
        "查花费",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert res.brake_triggered == "max_sql_retries"
    assert res.sql_attempts == 4
    assert "未能获取可验证的有效查询结果" in res.answer

    # End-to-end consecutive invalid args brake
    bad_arg_calls = [_tool_resp([(f"inv_{i}", "retrieve_context", "{not-json")]) for i in range(3)]
    client2 = _FakeChatClient(bad_arg_calls)
    runner2 = AgentRunner(router=ModelRouter(reasoning=client2), ports=_FakeAgentPorts())
    res2 = await runner2.run(
        "测试非法参数",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert res2.brake_triggered == "max_consecutive_invalid_args"


def test_budget_truncation_and_level1_pruning_protects_latest_summaries() -> None:
    assert effective_context_limit(200_000) == 200_000
    assert effective_context_limit(32_000) == 32_000
    assert effective_context_limit(500) == 1024
    assert effective_context_limit(200_000, hard_cap=128_000) == 128_000

    # Row & cell truncation
    big_rows = [{"col": "x" * 350, "n": i} for i in range(60)]
    preview, truncated = truncate_rows_preview(big_rows)
    assert truncated is True
    assert len(preview) == 40
    assert len(preview[0]["col"]) <= 200

    # Payload hard cap <= 20,000 chars and always valid JSON
    huge_payload = {"status": "ok", "rows": [{"v": "a" * 500} for _ in range(80)]}
    encoded = truncate_tool_payload(huge_payload)
    assert len(encoded) <= 20_000
    assert json.loads(encoded)["truncated"] is True

    # Level-1 pruning folds old tool output while keeping system, latest retrieval, and latest SQL
    old_big = "数据" * 800
    latest_ret = "规则" * 400
    latest_sql = "结果" * 400
    msgs = [
        ChatMessage(role="system", content="系统口径不可裁剪"),
        ChatMessage(role="user", content="查数据"),
        ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="old_sql", name="run_warehouse_sql", arguments="{}"),),
        ),
        ChatMessage(role="tool", tool_call_id="old_sql", name="run_warehouse_sql", content=old_big),
        ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="new_ret", name="retrieve_context", arguments="{}"),),
        ),
        ChatMessage(
            role="tool", tool_call_id="new_ret", name="retrieve_context", content=latest_ret
        ),
        ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="new_sql", name="run_warehouse_sql", arguments="{}"),),
        ),
        ChatMessage(
            role="tool", tool_call_id="new_sql", name="run_warehouse_sql", content=latest_sql
        ),
    ]
    pruned_msgs, did_prune = prune_old_tool_outputs(
        msgs,
        effective_limit=1000,
        estimated_tokens=750,
        fold_summaries={"old_sql": "[已折叠: obj_1 查出 50 行，详见最终结果清单]"},
    )
    assert did_prune is True
    assert pruned_msgs[0].content == "系统口径不可裁剪"
    assert pruned_msgs[3].content == "[已折叠: obj_1 查出 50 行，详见最终结果清单]"
    assert pruned_msgs[5].content == latest_ret
    assert pruned_msgs[7].content == latest_sql

    # Wide indexed columns compression
    wide_cols = [
        ColumnAsset(table_ref=TABLE_A, column_name="project_id", name="项目ID"),
        *(
            ColumnAsset(
                table_ref=TABLE_A,
                column_name=f"taxed_purchase_revenue_{d}",
                name=f"第{d}天收入",
                additivity="additive",
                unit="USD",
            )
            for d in range(180)
        ),
    ]
    compressed = compress_columns_for_llm(wide_cols)
    assert len(compressed) == 2
    assert compressed[1]["col_pattern"] == "taxed_purchase_revenue_{0..179}"
    assert compressed[1]["count"] == 180


def test_grounding_additivity_rules_large_table_and_zero_query_constants() -> None:
    # 1. Non-additive ratio cannot be averaged (0.50) or summed (1.00)
    roi_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_1",
            sql="SELECT project_id, roi_6 FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="project_id",
                    display_name="项目ID",
                    source_kind="column",
                    lane="green",
                ),
                ColumnDisplayMeta(
                    key="roi_6",
                    display_name="D6 ROI",
                    source_kind="metric",
                    lane="green",
                    unit="ratio_0_1",
                    additivity="non_additive",
                ),
            ),
            row_count=2,
        ),
        rows=({"project_id": 1, "roi_6": 0.40}, {"project_id": 2, "roi_6": 0.60}),
        display_rows=({"project_id": "1", "roi_6": "40%"}, {"project_id": "2", "roi_6": "60%"}),
    )
    bad_avg = verify_answer_numbers("两个项目平均 ROI 为 0.50。", [roi_obj])
    assert not bad_avg.passed
    assert bad_avg.severity == "hard_block"
    assert "0.50" in bad_avg.hard_block_numbers
    assert "0.50" in bad_avg.ungrounded_numbers

    bad_sum = verify_answer_numbers("两个项目合计 ROI 为 1.00。", [roi_obj])
    assert not bad_sum.passed
    assert bad_sum.severity == "hard_block"
    assert "1.00" in bad_sum.hard_block_numbers
    assert "1.00" in bad_sum.ungrounded_numbers

    good_diff = verify_answer_numbers(
        "项目 1 的 D6 ROI 为 40%，项目 2 为 60%，高出 20 个百分点（相对提升 50%）。",
        [roi_obj],
    )
    assert good_diff.passed, f"Unexpected ungrounded: {good_diff.ungrounded_numbers}"

    # 2. Additive column allows SUM, AVG, and single-row share
    cost_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_2",
            sql="SELECT project_id, cost FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="cost",
                    display_name="花费",
                    source_kind="metric",
                    lane="green",
                    unit="USD",
                    additivity="additive",
                ),
            ),
            row_count=2,
        ),
        rows=({"cost": 100.0}, {"cost": 300.0}),
        display_rows=({"cost": "$100.00"}, {"cost": "$300.00"}),
    )
    assert verify_answer_numbers("总花费 $400.00，均值 $200.00，后者占 75%。", [cost_obj]).passed

    # 3. Large table (>50 rows) O(N) pairing: adjacent & first-last allowed; non-adjacent blocked
    large_rows = tuple({"x": float(10_000 + i * 1_000)} for i in range(60))
    non_adj_diff = large_rows[7]["x"] - large_rows[2]["x"]  # 5000 (not raw, not adj, not range)
    large_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_big",
            sql="SELECT x FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="x",
                    display_name="指标X",
                    source_kind="derived",
                    lane="yellow",
                    additivity="non_additive",
                ),
            ),
            row_count=60,
        ),
        rows=large_rows,
        display_rows=tuple({"x": str(r["x"])} for r in large_rows),
    )
    assert verify_answer_numbers(
        f"首尾差值为 {large_rows[-1]['x'] - large_rows[0]['x']:.2f}。",
        [large_obj],
    ).passed
    assert not verify_answer_numbers(
        f"第 3 行与第 8 行差值为 {non_adj_diff:.2f}。",
        [large_obj],
    ).passed
    # Same diff IS allowed on a <=50-row table
    small_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_small",
            sql="SELECT x FROM t",
            columns=large_obj.meta.columns,
            row_count=20,
        ),
        rows=large_rows[:20],
        display_rows=large_obj.display_rows[:20],
    )
    assert verify_answer_numbers(
        f"第 3 行与第 8 行差值为 {non_adj_diff:.2f}。",
        [small_obj],
    ).passed

    # 4. Zero-query conceptual reply allows retrieved formula constants, blocks fabricated KPIs
    rules_text = ["cost_micros 必须除以 1000000 换算美元；未配置项目默认 target_roi = 1.0"]
    ok_concept = verify_answer_numbers(
        "微元除以 1000000 换算为美元，默认 target_roi=1.0（按 2026-06-01 口径，D6 指标有效）。",
        [],
        retrieved_constant_texts=rules_text,
    )
    assert ok_concept.passed, f"Unexpected ungrounded: {ok_concept.ungrounded_numbers}"

    bad_kpi = verify_answer_numbers(
        "昨日总花费 55,621.74 美元。",
        [],
        retrieved_constant_texts=rules_text,
    )
    assert not bad_kpi.passed
    assert "55,621.74" in bad_kpi.ungrounded_numbers


async def test_grounding_retry_once_and_second_failure_deterministic_fallback() -> None:
    # Case A: 2nd failure with non-poison soft_warn WITH DataObject -> preserve text + soft appendix
    client_with_data = _FakeChatClient(
        [
            _tool_resp([("r1", "retrieve_context", {"query": "花费"})]),
            _tool_resp(
                [
                    (
                        "s1",
                        "run_warehouse_sql",
                        {
                            "domain_code": "investment_analysis",
                            "sql": (
                                "SELECT SUM(cost_micros)/1000000.0 AS cost "
                                "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01'"
                            ),
                        },
                    )
                ]
            ),
            _text_resp("总花费为 $99,999.99。"),  # 1st fail -> silent retry
            _text_resp("修正后总花费仍为 $88,888.88。"),  # 2nd fail -> soft_warn keeps text + table
        ]
    )
    ports = _FakeAgentPorts(rows_by_sql_substring={"ads_daily": [{"cost": Decimal("1234.56")}]})
    runner = AgentRunner(router=ModelRouter(reasoning=client_with_data), ports=ports)
    res = await runner.run(
        "查 2026-06-01 花费",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert res.grounding_retries == 1
    assert res.grounding_passed is False
    assert res.grounding_severity == "soft_warn"
    assert res.grounding_fallback_used is False
    assert "修正后总花费仍为 $88,888.88。" in res.answer
    assert "数据核对提示" in res.answer
    assert "$1,234.56" in res.answer

    # Case B: 2nd failure WITHOUT any DataObject -> hard_block Fail-Closed honest refusal
    client_no_data = _FakeChatClient(
        [
            _text_resp("昨日花费是 55,621.74 美元。"),
            _text_resp("估算大约是 50,000 美元。"),
        ]
    )
    runner_no_data = AgentRunner(router=ModelRouter(reasoning=client_no_data), ports=ports)
    res_no = await runner_no_data.run(
        "昨日花费多少",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    assert res_no.grounding_retries == 1
    assert res_no.grounding_passed is False
    assert res_no.grounding_severity == "hard_block"
    assert res_no.grounding_fallback_used is True
    assert "55,621.74" not in res_no.answer
    assert "50,000" not in res_no.answer
    assert "未能获取可验证的有效查询结果" in res_no.answer

    # Case C: 2nd failure on non-additive SUM/AVG poison WITH DataObject -> hard_block discards text
    client_poison = _FakeChatClient(
        [
            _tool_resp([("r2", "retrieve_context", {"query": "花费"})]),
            _tool_resp(
                [
                    (
                        "s2",
                        "run_warehouse_sql",
                        {
                            "domain_code": "investment_analysis",
                            "sql": (
                                "SELECT project_id, AVG(cost_micros) / 1000000.0 AS avg_cost "
                                "FROM tianji_bi.ads_daily WHERE stat_date = '2026-06-01' "
                                "GROUP BY project_id"
                            ),
                        },
                    )
                ]
            ),
            _text_resp("两项目平均值为 0.50。"),  # 1st fail -> retry
            _text_resp("两项目合计值为 1.00。"),  # 2nd fail -> hard_block discards text
        ]
    )
    ports_poison = _FakeAgentPorts(
        rows_by_sql_substring={
            "ads_daily": [
                {"project_id": 1, "avg_cost": Decimal("0.40")},
                {"project_id": 2, "avg_cost": Decimal("0.60")},
            ]
        }
    )
    runner_poison = AgentRunner(router=ModelRouter(reasoning=client_poison), ports=ports_poison)
    res_poison = await runner_poison.run(
        "查两个项目的平均花费",
        access_scope=AccessScope(rls_filters={"project_id": ("1", "2")}),
        reference_date=REF_DATE,
    )
    assert res_poison.grounding_retries == 1
    assert res_poison.grounding_passed is False
    assert res_poison.grounding_severity == "hard_block"
    assert res_poison.grounding_fallback_used is True
    assert "1.00" not in res_poison.answer
    assert "0.4" in res_poison.answer
    assert "0.6" in res_poison.answer


def test_grounding_and_budget_adversarial_regressions() -> None:
    cost_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_1",
            sql="SELECT cost FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="cost",
                    display_name="花费",
                    source_kind="metric",
                    lane="green",
                    unit="USD",
                    additivity="additive",
                ),
            ),
            row_count=1,
        ),
        rows=({"cost": Decimal("14949.56")},),
        display_rows=({"cost": "$14,949.56"},),
    )
    # Markdown bullet '- $14,949.56' must NOT be parsed as negative -14949.56
    assert verify_answer_numbers("- $14,949.56\n- 占比来自有效区间", [cost_obj]).passed
    # Conjunction '项目 1、2 和 3' and standalone month '5月'
    assert verify_answer_numbers("项目 1、2 和 3 在 5月 的花费为 $14,949.56。", [cost_obj]).passed
    # Fabricated KPI counts after '共有/共' must NOT be skipped
    assert not verify_answer_numbers("昨日共有 99999 个新用户，共 88888 次点击。", []).passed
    # Glued KPI ratios like 'ROI999.99%' and 'LTV5.88' must NOT be skipped
    assert not verify_answer_numbers("昨日ROI999.99%，LTV5.88。", []).passed
    # Masked privacy values (e.g. phone 138****5678) must NOT trigger false positives
    masked_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_m",
            sql="SELECT phone FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="phone",
                    display_name="手机",
                    source_kind="column",
                    lane="green",
                    is_masked=True,
                ),
            ),
            row_count=1,
        ),
        rows=({"phone": "138****5678"},),
        display_rows=({"phone": "138****5678"},),
    )
    assert verify_answer_numbers("联系方式：138****5678", [masked_obj]).passed
    # Comma-formatted discrete IDs from ResultTranslator match exact_id_values (no fuzzy tol)
    id_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_id",
            sql="SELECT customer_id FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="customer_id",
                    display_name="账户ID",
                    source_kind="column",
                    lane="green",
                ),
            ),
            row_count=1,
        ),
        rows=({"customer_id": 1003003003},),
        display_rows=({"customer_id": "1,003,003,003"},),
    )
    assert verify_answer_numbers("| 1,003,003,003 |", [id_obj]).passed
    assert not verify_answer_numbers("| 1,003,003,004 |", [id_obj]).passed

    # Budget: single oversized verified_query must drop cleanly and ALWAYS emit valid JSON
    huge = {
        "status": "ok",
        "rules": [{"code": "r1"}],
        "verified_queries": [{"sql": 'SELECT "a" ' * 1200}],
    }
    truncated = truncate_tool_payload(huge, max_chars=2000)
    assert len(truncated) <= 2000
    parsed = json.loads(truncated)
    assert parsed["rules"] == [{"code": "r1"}]

    # Budget: expand_table following retrieve_context must NOT evict latest retrieve_context
    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="q"),
        ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="c1", name="retrieve_context", arguments="{}"),),
        ),
        ChatMessage(
            role="tool", tool_call_id="c1", name="retrieve_context", content="业务规则" * 400
        ),
        ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="c2", name="expand_table", arguments="{}"),),
        ),
        ChatMessage(role="tool", tool_call_id="c2", name="expand_table", content="表字段" * 400),
    ]
    pruned_msgs, did_prune = prune_old_tool_outputs(
        msgs, effective_limit=1000, estimated_tokens=900
    )
    assert did_prune is False
    assert pruned_msgs[3].content == "业务规则" * 400

    # Zero-padded numbered columns (col_01..col_04) must NOT lose leading zeros in compression
    padded_cols = [
        ColumnAsset(table_ref=TABLE_A, column_name=f"col_0{i}", name=f"列{i}") for i in range(1, 6)
    ]
    comp = compress_columns_for_llm(padded_cols)
    assert len(comp) == 5
    assert [c["col"] for c in comp] == ["col_01", "col_02", "col_03", "col_04", "col_05"]


async def test_session_history_replaces_hallucinated_text_and_handles_mid_batch_brake() -> None:
    store = InMemorySessionStore()
    ports = _FakeAgentPorts(rows_by_sql_substring={"ads_daily": [{"cost": Decimal("100.00")}]})
    client = _FakeChatClient(
        [
            _text_resp("昨日花费 99,999.99 美元。"),
            _text_resp("修正为 88,888.88 美元。"),
        ]
    )
    runner = AgentRunner(
        router=ModelRouter(reasoning=client),
        ports=ports,
        session_store=store,
    )
    res = await runner.run(
        "查花费",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        session_id="sess-clean",
        reference_date=REF_DATE,
    )
    saved = await store.load("sess-clean")
    assert saved is not None
    assert saved.messages[-1].role == "assistant"
    assert saved.messages[-1].content == res.answer
    assert "88,888.88" not in (saved.messages[-1].content or "")

    # Mid-batch hard brake closes remaining sibling tool calls with status='interrupted'
    store2 = InMemorySessionStore()
    client2 = _FakeChatClient(
        [
            _tool_resp(
                [
                    ("b1", "retrieve_context", "{bad-json"),
                    ("b2", "retrieve_context", "{bad-json"),
                    ("b3", "retrieve_context", "{bad-json"),
                    ("b4", "retrieve_context", '{"query":"ok"}'),
                ]
            )
        ]
    )
    runner2 = AgentRunner(
        router=ModelRouter(reasoning=client2),
        ports=ports,
        session_store=store2,
    )
    res2 = await runner2.run(
        "批量参数异常",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        session_id="sess-batch",
        reference_date=REF_DATE,
    )
    assert res2.brake_triggered == "max_consecutive_invalid_args"
    saved2 = await store2.load("sess-batch")
    assert saved2 is not None
    tool_msgs = [m for m in saved2.messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_msgs] == ["b1", "b2", "b3", "b4"]
    assert json.loads(tool_msgs[3].content or "{}")["status"] == "interrupted"
    assert saved2.messages[-1].role == "assistant"


def test_grounding_markdown_bold_and_sql_compression_regressions() -> None:
    from datapilot.agent.tools import _compress_sql_for_llm

    obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_1",
            sql="SELECT cost_usd, roi_6 FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="cost_usd",
                    display_name="花费",
                    source_kind="column",
                    lane="green",
                    unit="USD",
                    additivity="additive",
                ),
                ColumnDisplayMeta(
                    key="roi_6",
                    display_name="D6 ROI",
                    source_kind="metric",
                    lane="green",
                    unit="ratio_0_1",
                    additivity="non_additive",
                ),
            ),
            row_count=2,
        ),
        rows=(
            {"cost_usd": Decimal("14805.64"), "roi_6": Decimal("0.40")},
            {"cost_usd": Decimal("18781.31"), "roi_6": Decimal("0.60")},
        ),
        display_rows=(
            {"cost_usd": "$14,805.64", "roi_6": "40%"},
            {"cost_usd": "$18,781.31", "roi_6": "60%"},
        ),
    )

    # Markdown bold numbers must NOT be sliced by masked-privacy regex
    ok_bold = verify_answer_numbers(
        "按 5 维键预聚合后，总花费为 **$33,586.95**（合计 **33,586.95** 美元，"
        "按 cost_micros / 1000000.0 × 100% 换算）；脱敏示例 138****5678 与 a***@example.com。",
        [obj],
    )
    assert ok_bold.passed is True, ok_bold.ungrounded_numbers

    # Hallucinated non-additive sum & KPI counts must STILL fail
    bad_sum = verify_answer_numbers("合计 ROI 为 **1.00**，共有 99999 个新用户。", [obj])
    assert bad_sum.passed is False
    assert "1.00" in bad_sum.ungrounded_numbers
    assert "99999" in bad_sum.ungrounded_numbers

    # Wide-column reference_sql compression folds long 0..179 chains semantically while
    # preserving short 0..6 chains verbatim and keeping outer SELECT intact
    rev_6_terms = " + ".join(
        f"COALESCE(taxed_purchase_revenue_{d}, 0) + COALESCE(total_ad_revenue_{d}, 0)"
        for d in range(7)
    )
    rev_max_terms = " + ".join(
        f"COALESCE(taxed_purchase_revenue_{d}, 0) + COALESCE(total_ad_revenue_{d}, 0)"
        for d in range(180)
    )
    paired_wide_sql = (
        f"WITH ltv_agg AS (\n  SELECT SUM({rev_6_terms}) AS rev_6,\n"
        f"         SUM({rev_max_terms}) AS rev_max\n  FROM t\n)\n"
        "SELECT ROUND(SUM(rev_6) / NULLIF(SUM(rev_max), 0) * 1.1 * 100.0, 2) AS dazheng_roi\n"
        "FROM ltv_agg"
    )
    compressed = _compress_sql_for_llm(paired_wide_sql)
    assert len(compressed) <= 3_000
    assert "AS rev_6," in compressed
    assert "COALESCE(total_ad_revenue_6, 0)) AS rev_6" in compressed
    assert "/* ... same pattern for indices 2..178 ... */" in compressed
    assert "COALESCE(total_ad_revenue_179, 0)) AS rev_max" in compressed
    assert "AS dazheng_roi" in compressed

    # Stage-2 fallback on non-repetitive oversized SQL respects max_chars cleanly on word bounds
    non_rep_sql = "SELECT " + ", ".join(f"metric_col_{i:03d}" for i in range(120)) + " FROM t"
    trimmed = _compress_sql_for_llm(non_rep_sql, max_chars=400)
    assert len(trimmed) <= 400
    assert "chars omitted" in trimmed
    assert "FROM t" in trimmed


def test_system_prompt_decouples_tools_and_execution_mode() -> None:
    from datapilot.agent.prompts import DomainSummary, build_system_prompt
    from datapilot.llm.chat import ToolDefinition

    custom_tool = ToolDefinition(
        name="custom_probe",
        description="自定义探查工具",
        parameters={"type": "object", "properties": {}},
    )
    fast_prompt = build_system_prompt(
        reference_date=REF_DATE,
        available_domains=[DomainSummary(code="d1", name="测试域")],
        tools=[custom_tool],
        mode="fast",
    )
    assert "`custom_probe`" in fast_prompt
    assert "自定义探查工具" in fast_prompt
    assert "1~2 条" in fast_prompt
    # No hardcoded unmounted tool names or overfitted period_no patch
    for forbidden in (
        "retrieve_context",
        "expand_table",
        "find_join_paths",
        "run_warehouse_sql",
        "period_no",
    ):
        assert forbidden not in fast_prompt

    deep_prompt = build_system_prompt(
        reference_date=REF_DATE,
        available_domains=[DomainSummary(code="d1", name="测试域")],
        tools=[custom_tool],
        mode="deep",
    )
    assert "深度分析模式" in deep_prompt
    assert "1~2 条" not in deep_prompt


async def test_tiered_grounding_short_dates_small_ints_and_total_tokens_accounting() -> None:
    obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_1",
            sql="SELECT stat_date, cost_usd, roi_6 FROM t",
            columns=(
                ColumnDisplayMeta(
                    key="stat_date",
                    display_name="日期",
                    source_kind="column",
                    lane="green",
                ),
                ColumnDisplayMeta(
                    key="cost_usd",
                    display_name="花费",
                    source_kind="metric",
                    lane="green",
                    unit="USD",
                    additivity="additive",
                ),
                ColumnDisplayMeta(
                    key="roi_6",
                    display_name="D6 ROI",
                    source_kind="metric",
                    lane="green",
                    unit="ratio_0_1",
                    additivity="non_additive",
                ),
            ),
            row_count=2,
        ),
        rows=(
            {"stat_date": "2026-06-15", "cost_usd": Decimal("100.00"), "roi_6": Decimal("0.40")},
            {"stat_date": "2026-06-16", "cost_usd": Decimal("1.00"), "roi_6": Decimal("0.60")},
        ),
        display_rows=(
            {"stat_date": "2026-06-15", "cost_usd": "$100.00", "roi_6": "40%"},
            {"stat_date": "2026-06-16", "cost_usd": "$1.00", "roi_6": "60%"},
        ),
    )

    # Short dates (06-15, 06/16) and bare conversational small integers (1, 2) must pass cleanly
    ok_short = verify_answer_numbers(
        "在 06-15 与 06/16 这 2 个样本日中，仅有 1 个低花费日（花费 $1.00），"
        "D6 ROI 分别为 40% 与 60%。",
        [obj],
    )
    assert ok_short.passed is True, ok_short.ungrounded_numbers
    assert ok_short.severity == "pass"

    # Because 1.00 legitimately exists in cost_usd, 1.00 must NOT enter forbidden_values;
    # 0.50 (non-additive AVG not in any valid column) MUST still trigger hard_block.
    bad_avg = verify_answer_numbers("两日平均 ROI 为 0.50。", [obj])
    assert bad_avg.passed is False
    assert bad_avg.severity == "hard_block"
    assert "0.50" in bad_avg.hard_block_numbers

    # total_tokens must preserve prior step reasoning tokens even if a later step omits total_tokens
    step1 = ChatResponse(
        message=ChatMessage(
            role="assistant",
            tool_calls=(
                ChatToolCall(id="r1", name="retrieve_context", arguments='{"query":"花费"}'),
            ),
        ),
        usage=TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=200),  # +80 thought
        model="fake-reasoner",
    )
    step2 = ChatResponse(
        message=ChatMessage(role="assistant", content="你好，无须查库。"),
        usage=TokenUsage(prompt_tokens=150, completion_tokens=10, total_tokens=None),
        model="fake-reasoner",
    )
    ports = _FakeAgentPorts()
    runner = AgentRunner(
        router=ModelRouter(reasoning=_FakeChatClient([step1, step2])),
        ports=ports,
    )
    res = await runner.run(
        "你好",
        access_scope=AccessScope(rls_filters={"project_id": ("1",)}),
        reference_date=REF_DATE,
    )
    # 200 (step1 incl. 80 thought tokens) + 160 (step2 fallback prompt+completion) = 360
    assert res.total_tokens == 360
