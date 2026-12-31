"""Offline unit tests for fresh-context Function Calling Self-Judge (Spec D)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import date
from typing import Any

from datapilot.agent.budget import JUDGE_REVISION_PREFIX, _is_real_user_turn
from datapilot.agent.grounding import MaterializedDataObject
from datapilot.agent.judge import (
    build_judge_dossier,
    build_judge_revision_prompt,
    extract_semantic_evidence_from_messages,
    run_self_judge,
)
from datapilot.core.contracts import (
    ChatMessage,
    ChatToolCall,
    ColumnDisplayMeta,
    DataObjectMeta,
)
from datapilot.llm.chat import ChatResponse, LlmError, ModelRouter, TokenUsage, ToolDefinition


class _ScriptedJudgeClient:
    def __init__(
        self, outcomes: Sequence[ChatResponse | Exception], model: str = "judge-v1"
    ) -> None:
        self._outcomes = list(outcomes)
        self._model = model
        self.calls: list[dict[str, Any]] = []

    @property
    def model_name(self) -> str:
        return self._model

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
        del temperature, step_hint
        self.calls.append(
            {
                "messages": list(messages),
                "tools": [t.name for t in tools],
                "tool_choice": tool_choice,
                "max_tokens": max_tokens,
            }
        )
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def aclose(self) -> None:
        return None


def _verdict_resp(payload: dict[str, Any], tc_id: str = "jc_1") -> ChatResponse:
    return ChatResponse(
        message=ChatMessage(
            role="assistant",
            content=None,
            tool_calls=(
                ChatToolCall(
                    id=tc_id,
                    name="submit_judge_verdict",
                    arguments=json.dumps(payload, ensure_ascii=False),
                ),
            ),
        ),
        usage=TokenUsage(prompt_tokens=150, completion_tokens=40, total_tokens=190),
        model="judge-heterogeneous",
    )


def _sample_object() -> MaterializedDataObject:
    meta = DataObjectMeta(
        obj_id="obj_1",
        sql="SELECT country, SUM(cost) AS cost FROM ads_daily GROUP BY country",
        columns=(
            ColumnDisplayMeta(
                key="country",
                display_name="国家",
                source_kind="column",
                lane="green",
                value_type="categorical",
                semantic_role="dimension",
            ),
            ColumnDisplayMeta(
                key="cost",
                display_name="花费",
                source_kind="metric",
                lane="green",
                unit="USD",
                additivity="additive",
                value_type="numeric",
                semantic_role="measure",
            ),
        ),
        row_count=2,
        lane="green",
    )
    return MaterializedDataObject(
        meta=meta,
        rows=({"country": "US", "cost": 20000.0}, {"country": "JP", "cost": 50000.0}),
        display_rows=(
            {"country": "US", "cost": "$20,000.00"},
            {"country": "JP", "cost": "$50,000.00"},
        ),
    )


def test_extract_semantic_evidence_from_messages_survives_restart_and_deduplicates() -> None:
    msgs = [
        ChatMessage(role="system", content="sys"),
        ChatMessage(role="user", content="深度复盘 ROAS"),
        ChatMessage(
            role="tool",
            name="retrieve_context",
            tool_call_id="t1",
            content=json.dumps(
                {
                    "status": "ok",
                    "metrics": [
                        {
                            "code": "roi_6",
                            "name": "6日ROI",
                            "kind": "single",
                            "routes": [
                                {
                                    "table_ref": "mysql:db.ads_daily",
                                    "expr": "SUM(rev_6)/NULLIF(SUM(cost),0)",
                                }
                            ],
                            "additivity": "non_additive",
                        }
                    ],
                    "rules": [{"code": "r_mat", "name": "D6成熟期", "desc": "近6天数据未成熟"}],
                    "tables": [
                        {
                            "table_ref": "mysql:db.ads_daily",
                            "name": "投放日表",
                            "watermark_date": "2026-06-15",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        ),
        ChatMessage(
            role="tool",
            name="expand_table",
            tool_call_id="t2",
            content=json.dumps(
                {
                    "status": "ok",
                    "table": {
                        "table_ref": "mysql:db.ads_daily",
                        "name": "投放日表",
                        "watermark_date": "2026-06-15",
                        "grain": "day,country",
                    },
                    "rules": [{"code": "r_mat", "name": "D6成熟期", "desc": "近6天数据未成熟"}],
                },
                ensure_ascii=False,
            ),
        ),
    ]
    ev = extract_semantic_evidence_from_messages(msgs)
    assert len(ev["metrics"]) == 1
    assert ev["metrics"][0]["code"] == "roi_6"
    assert len(ev["rules"]) == 1
    assert ev["tables"][0]["watermark_date"] == "2026-06-15"
    assert ev["tables"][0]["grain"] == "day,country"

    dossier = build_judge_dossier(
        question="深度分析 6 月美区下滑",
        reference_date=date(2026, 6, 16),
        ask_reply="排除测试项目",
        semantic_evidence=ev,
        data_objects=[_sample_object()],
        draft_answer="美国花费 50000 排第一",
        report_blocks=[],
    )
    assert "排除测试项目" in dossier
    assert "近6天数据未成熟" in dossier
    assert "SELECT country, SUM(cost) AS cost" in dossier


async def test_self_judge_pass_caveat_revise_and_revision_prompt_prefix() -> None:
    # 1. Pass verdict
    c_pass = _ScriptedJudgeClient(
        [_verdict_resp({"verdict": "pass", "summary": "口径与数据一致", "issues": []})]
    )
    rev, usage = await run_self_judge(
        router=ModelRouter(reasoning=c_pass, judge=c_pass),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={"metrics": [], "rules": [], "tables": []},
        data_objects=[_sample_object()],
        draft_answer="日本花费 $50,000，美国花费 $20,000。",
        report_blocks=[],
    )
    assert rev.status == "pass"
    assert rev.model == "judge-heterogeneous"
    assert usage.total_tokens == 190
    assert c_pass.calls[0]["tools"] == ["submit_judge_verdict"]
    assert c_pass.calls[0]["tool_choice"] == {
        "type": "function",
        "function": {"name": "submit_judge_verdict"},
    }

    # 2. Medium-only issues normalize to caveat_only even if model passed verdict="revise"
    c_med = _ScriptedJudgeClient(
        [
            _verdict_resp(
                {
                    "verdict": "revise",
                    "summary": "建议补充素材维度",
                    "issues": [
                        {
                            "category": "incomplete_scope",
                            "severity": "medium",
                            "finding": "仅拆到国家维度",
                            "suggestion": "下一步可继续拆素材维度",
                        }
                    ],
                }
            )
        ]
    )
    rev_med, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_med, judge=c_med),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="正文",
        report_blocks=[],
    )
    assert rev_med.status == "caveat_only"
    assert len(rev_med.issues) == 1

    # 3. High issue triggers revise + prompt skipped by _is_real_user_turn()
    c_high = _ScriptedJudgeClient(
        [
            _verdict_resp(
                {
                    "verdict": "revise",
                    "summary": "实体张冠李戴",
                    "issues": [
                        {
                            "category": "entity_swap",
                            "severity": "high",
                            "finding": "把日本 50000 和美国 20000 写反了",
                            "suggestion": "更正为日本最高、美国次之",
                        }
                    ],
                }
            )
        ]
    )
    rev_high, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_high, judge=c_high),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="美国花费 50000",
        report_blocks=[],
    )
    assert rev_high.status == "revise"
    prompt = build_judge_revision_prompt(rev_high)
    assert prompt.startswith(JUDGE_REVISION_PREFIX)
    assert _is_real_user_turn(ChatMessage(role="user", content=prompt)) is False


async def test_self_judge_vendor_tool_choice_fallback_format_retry_and_fail_open() -> None:
    # 1. Object tool_choice 400 -> fallback "required" -> plain text -> 1 format retry succeeds!
    c_recover = _ScriptedJudgeClient(
        [
            LlmError("tool_choice object unsupported", status_code=400, retryable=False),
            ChatResponse(
                message=ChatMessage(role="assistant", content="报告看起来没问题"),
                usage=TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110),
                model="judge-v1",
            ),
            LlmError("tool_choice object unsupported", status_code=400, retryable=False),
            _verdict_resp({"verdict": "pass", "summary": "重试后通过", "issues": []}),
        ]
    )
    rev, usage = await run_self_judge(
        router=ModelRouter(reasoning=c_recover, judge=c_recover),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="日本花费 50000",
        report_blocks=[],
    )
    assert rev.status == "pass"
    assert rev.summary == "重试后通过"
    assert usage.total_tokens == 300
    assert c_recover.calls[0]["max_tokens"] is None
    assert c_recover.calls[1]["tool_choice"] == "required"

    # 1b. Length-truncated response without tool call surfaces clear truncation reason
    len_trunc = ChatResponse(
        message=ChatMessage(role="assistant", content=""),
        usage=TokenUsage(prompt_tokens=100, completion_tokens=1500, total_tokens=1600),
        model="judge-v1",
        finish_reason="length",
    )
    c_len = _ScriptedJudgeClient([len_trunc, len_trunc])
    rev_len, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_len, judge=c_len),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="正文",
        report_blocks=[],
    )
    assert rev_len.status == "degraded"
    assert "截断" in (rev_len.error_message or "")

    # 2. Malformed JSON twice -> fail-open degraded
    bad_tc = ChatResponse(
        message=ChatMessage(
            role="assistant",
            tool_calls=(ChatToolCall(id="bad1", name="submit_judge_verdict", arguments="{broken"),),
        ),
        usage=TokenUsage(prompt_tokens=80, completion_tokens=20, total_tokens=100),
        model="judge-v1",
    )
    c_bad = _ScriptedJudgeClient([bad_tc, bad_tc])
    rev_deg, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_bad, judge=c_bad),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="正文",
        report_blocks=[],
    )
    assert rev_deg.status == "degraded"
    assert rev_deg.error_message is not None

    # 3. Exhausted upstream LlmError -> fail-open degraded
    c_err = _ScriptedJudgeClient(
        [LlmError("upstream 504 timeout", status_code=504, retryable=True)]
    )
    rev_err, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_err, judge=c_err),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="正文",
        report_blocks=[],
    )
    assert rev_err.status == "degraded"
    assert "504" in (rev_err.error_message or "")


def test_dossier_prioritizes_referenced_and_parent_objects_before_truncation() -> None:
    bulky_early = [
        MaterializedDataObject(
            meta=DataObjectMeta(
                obj_id=f"obj_{i}",
                source_kind="warehouse",
                sql=f"SELECT '{'x' * 1500}' AS pad, {i} AS seq FROM tianji_bi.ads_daily",
                columns=(
                    ColumnDisplayMeta(
                        key="seq", display_name="序号", source_kind="derived", lane="green"
                    ),
                ),
                row_count=1,
            ),
            rows=({"seq": i},),
            display_rows=({"seq": str(i)},),
        )
        for i in range(1, 16)
    ]
    parent_wh = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_16",
            source_kind="warehouse",
            sql="SELECT project_id, SUM(cost_micros)/1e6 AS cost_usd FROM tianji_bi.ads_daily",
            columns=(
                ColumnDisplayMeta(
                    key="cost_usd", display_name="花费", source_kind="derived", lane="green"
                ),
            ),
            row_count=1,
        ),
        rows=({"cost_usd": 9999.0},),
        display_rows=({"cost_usd": "9999.0"},),
    )
    final_chart_obj = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_20",
            source_kind="duckdb",
            sql="SELECT cost_usd FROM obj_16",
            parent_obj_ids=("obj_16",),
            columns=(
                ColumnDisplayMeta(
                    key="cost_usd", display_name="花费", source_kind="derived", lane="green"
                ),
            ),
            row_count=1,
        ),
        rows=({"cost_usd": 9999.0},),
        display_rows=({"cost_usd": "9999.0"},),
    )

    dossier = build_judge_dossier(
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[*bulky_early, parent_wh, final_chart_obj],
        draft_answer="总花费 9999",
        report_blocks=[{"block_id": "b1", "kind": "chart", "title": "趋势", "obj_id": "obj_20"}],
    )
    part3 = dossier.split("## 卷宗 3：")[1].split("## 卷宗 4：")[0]
    assert '"obj_id":"obj_20"' in part3
    assert '"obj_id":"obj_16"' in part3
    assert part3.index('"obj_id":"obj_20"') < part3.index('"obj_id":"obj_16"')
    assert '"obj_id":"obj_1"' not in part3


def test_extract_semantic_evidence_matches_real_tools_serializer_contract() -> None:
    from datapilot.agent.tools import (
        _serialize_metric,
        _serialize_rule,
        _serialize_table_view,
        _serialize_value_anchor,
    )
    from datapilot.semantic.assets import (
        ColumnAsset,
        CompositeMetricAsset,
        MetricRoute,
        RuleAsset,
        SingleMetricAsset,
        TableAsset,
        ValueAnchorAsset,
    )
    from datapilot.semantic.retriever import TableDetailView

    single_metric = SingleMetricAsset(
        domain_code="investment_analysis",
        code="cost_usd",
        name="总花费",
        description="按微元折算的美元花费",
        additivity="additive",
        unit="USD",
        routes=[
            MetricRoute(
                table_ref="doris_main:tianji_bi.ads_daily",
                expression="SUM(cost_micros) / 1000000.0",
                filter="status = 'active'",
            )
        ],
    )
    comp_metric = CompositeMetricAsset(
        domain_code="investment_analysis",
        code="roi_6",
        name="6日ROI",
        description="D6 税后回本率",
        additivity="non_additive",
        unit="%",
        algorithm="SUM(rev_6) * 100 / NULLIF(SUM(cost_usd), 0)",
        depends_on_tables=["doris_main:tianji_bi.ads_daily"],
        depends_on_metrics=["cost_usd"],
        reference_sql="SELECT SUM(rev_6) / NULLIF(SUM(cost), 0) FROM t",
    )
    rule = RuleAsset(
        domain_code="investment_analysis",
        code="r_active_only",
        name="仅统计启用项目",
        description="默认排除测试和停用项目",
        sql_condition="p.status = 1",
    )
    tv = TableDetailView(
        table=TableAsset(
            datasource="doris_main",
            table_fqn="tianji_bi.ads_daily",
            name="投放日表",
            category="business",
            grain="project_id, stat_date",
            partition_column="stat_date",
            lookback_days=7,
            default_filter="is_deleted = 0",
        ),
        columns=(
            ColumnAsset(
                table_ref="doris_main:tianji_bi.ads_daily",
                column_name="cost_micros",
                name="花费微元",
            ),
        ),
        watermark_date="2026-06-15",
    )
    anchor = ValueAnchorAsset(
        table_ref="doris_main:tianji_bi.ads_daily",
        column_name="channel_id",
        raw_value="1",
        label="Facebook",
    )
    receipt = {
        "metrics": [_serialize_metric(single_metric), _serialize_metric(comp_metric)],
        "rules": [_serialize_rule(rule)],
        "tables": [_serialize_table_view(tv)],
        "value_anchors": [_serialize_value_anchor(anchor)],
    }
    expand_receipt = {
        "table": _serialize_table_view(tv),
        "rules": [_serialize_rule(rule)],
        "value_anchors": [_serialize_value_anchor(anchor)],
    }
    ev = extract_semantic_evidence_from_messages(
        [
            ChatMessage(
                role="tool",
                name="retrieve_context",
                tool_call_id="tc_real_1",
                content=json.dumps(receipt, ensure_ascii=False),
            ),
            ChatMessage(
                role="tool",
                name="expand_table",
                tool_call_id="tc_real_2",
                content=json.dumps(expand_receipt, ensure_ascii=False),
            ),
        ]
    )
    by_code = {m["code"]: m for m in ev["metrics"]}
    assert by_code["cost_usd"]["routes"][0]["expr"] == "SUM(cost_micros) / 1000000.0"
    assert by_code["cost_usd"]["routes"][0]["filter"] == "status = 'active'"
    assert by_code["roi_6"]["algorithm"].startswith("SUM(rev_6)")
    assert ev["rules"][0]["desc"] == "默认排除测试和停用项目"
    assert ev["rules"][0]["sql"] == "p.status = 1"
    assert ev["tables"][0]["default_filter"] == "is_deleted = 0"
    assert ev["tables"][0]["lookback_days"] == 7
    assert ev["tables"][0]["watermark_date"] == "2026-06-15"
    assert len(ev["value_anchors"]) == 1
    assert ev["value_anchors"][0] == {
        "table_ref": "doris_main:tianji_bi.ads_daily",
        "col": "channel_id",
        "raw": "1",
        "label": "Facebook",
    }


def test_dossier_budgets_protect_rules_and_use_display_rows_with_valid_json() -> None:
    huge_metrics = [{"code": f"m_{i}", "reference_sql": "SELECT " + ("x" * 2000)} for i in range(6)]
    semantic_ev = {
        "metrics": huge_metrics,
        "rules": [{"code": "r1", "name": "成熟期规则", "desc": "近7天未成熟", "sql": "status=1"}],
        "tables": [{"table_ref": "db.t", "watermark_date": "2026-06-15", "lookback_days": 7}],
        "value_anchors": [{"col": "channel_id", "raw": "1", "label": "Facebook"}],
    }
    wide_rows = tuple({"channel_id": 1, "cost": 50000000000 + i} for i in range(40))
    wide_display: tuple[dict[str, str | None], ...] = tuple(
        {"channel_id": "Facebook", "cost": f"${50000 + i}.00"} for i in range(40)
    )
    obj_a = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_a",
            source_kind="warehouse",
            sql="SELECT channel_id, SUM(cost_micros) AS cost FROM t GROUP BY 1",
            columns=(
                ColumnDisplayMeta(
                    key="channel_id", display_name="渠道", source_kind="column", lane="green"
                ),
                ColumnDisplayMeta(
                    key="cost", display_name="花费", source_kind="metric", lane="green"
                ),
            ),
            row_count=40,
        ),
        rows=wide_rows,
        display_rows=wide_display,
    )
    obj_b = MaterializedDataObject(
        meta=DataObjectMeta(
            obj_id="obj_b",
            source_kind="duckdb",
            sql="SELECT * FROM obj_a LIMIT 10",
            parent_obj_ids=("obj_a",),
            columns=obj_a.meta.columns,
            row_count=10,
        ),
        rows=wide_rows[:10],
        display_rows=wide_display[:10],
    )
    dossier = build_judge_dossier(
        question="对比渠道花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence=semantic_ev,
        data_objects=[obj_a, obj_b],
        draft_answer="Facebook 花费 $50000.00",
        report_blocks=[{"block_id": "b1", "kind": "chart", "title": "渠道", "obj_id": "obj_b"}],
    )
    part2_raw = dossier.split("## 卷宗 2：本轮召回的权威语义口径、规则与水位线\n")[1].split(
        "\n\n## 卷宗 3："
    )[0]
    part2 = json.loads(part2_raw)
    assert part2["rules"][0]["desc"] == "近7天未成熟"
    assert part2["tables"][0]["watermark_date"] == "2026-06-15"

    part3_raw = dossier.split("## 卷宗 3：本轮真实执行的数据对象证据（SQL + 表头 + 预览行）\n")[
        1
    ].split("\n\n## 卷宗 4：")[0]
    part3 = json.loads(part3_raw)
    assert [entry["obj_id"] for entry in part3] == ["obj_b", "obj_a"]
    assert part3[0]["preview_rows"][0]["channel_id"] == "Facebook"
    assert part3[0]["preview_rows"][0]["cost"] == "$50000.00"


async def test_judge_rejects_empty_revise_issues_and_falls_back_on_422() -> None:
    empty_revise = _verdict_resp({"verdict": "revise", "summary": "有错但没列", "issues": []}, "j1")
    valid_pass = _verdict_resp({"verdict": "pass", "summary": "复核无误", "issues": []}, "j2")
    c_val = _ScriptedJudgeClient(
        [
            LlmError("422 unprocessable tool_choice", status_code=422, retryable=False),
            empty_revise,
            valid_pass,
        ]
    )
    rev, _ = await run_self_judge(
        router=ModelRouter(reasoning=c_val, judge=c_val),
        question="分析花费",
        reference_date=date(2026, 6, 16),
        ask_reply=None,
        semantic_evidence={},
        data_objects=[_sample_object()],
        draft_answer="美国花费 50000",
        report_blocks=[],
    )
    assert rev.status == "pass"
    assert c_val.calls[1]["tool_choice"] == "required"
    assert len(c_val.calls) == 3
