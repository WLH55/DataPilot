"""Unit tests for post-execution gates: dual output, anti-NULL, 0-row probes, 0-token grounding."""

from __future__ import annotations

from pathlib import Path

import pytest

from datapilot.core.contracts import Additivity
from datapilot.core.errors import RecoverableToolError
from datapilot.core.security import RowFilter, TableGrant, UserContext
from datapilot.data.guardrails import GuardrailContext, TableGuardrailSpec, validate_and_rewrite_sql
from datapilot.data.post_gates import (
    build_dual_output,
    build_zero_row_probes,
    check_select_null_cheat,
    format_grounded_fallback_summary,
    verify_answer_numbers,
)
from datapilot.data.storage import ParquetStore


def test_dual_output_truncates_rows_cells_and_total_chars(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    rows = [{"row_id": i, "note": f"row_{i}_" + ("x" * 500)} for i in range(500)]
    meta = store.write_rows(
        "obj_large", columns=("row_id", "note"), rows=rows, source_kind="warehouse"
    )

    assert len(store.read_rows(meta)) == 500
    preview = build_dual_output(meta, rows)
    assert preview.obj_id == "obj_large"
    assert preview.total_rows == 500
    assert 0 < preview.shown_rows <= 40
    assert preview.shown_rows == len(preview.rows)
    assert preview.truncated_rows is True
    assert preview.truncated_chars is True
    assert len(preview.rendered_text) <= 8000
    assert all(len(str(row["note"])) <= 200 for row in preview.rows)

    tight = build_dual_output(meta, rows[:10], max_total_chars=120)
    assert len(tight.rendered_text) <= 120
    assert tight.truncated_chars is True
    assert tight.shown_rows == len(tight.rows)


def test_dual_output_masks_pii_columns_irreversibly(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    rows: list[dict[str, str | None]] = [
        {"user_name": "alice", "api_key": "sk-secret-token-9999", "phone": "13812345678"},
        {"user_name": "bob", "api_key": None, "phone": "13987654321"},
    ]
    meta = store.write_rows(
        "obj_pii", columns=("user_name", "api_key", "phone"), rows=rows, source_kind="warehouse"
    )
    preview = build_dual_output(meta, rows, pii_columns=frozenset({"API_KEY", "phone"}))

    assert preview.truncated_rows is False
    assert preview.rows[0]["api_key"] == "***"
    assert preview.rows[0]["phone"] == "***"
    assert preview.rows[1]["api_key"] is None
    assert "sk-secret-token-9999" not in preview.rendered_text
    assert "13812345678" not in preview.rendered_text
    assert "13987654321" not in preview.rendered_text
    assert "***" in preview.rendered_text


def test_check_select_null_cheat_blocks_tableless_null_and_allows_real_aggregates() -> None:
    with pytest.raises(RecoverableToolError) as exc_info:
        check_select_null_cheat(
            "SELECT NULL AS cost, NULL AS cpi", "mysql", [{"cost": None, "cpi": None}]
        )
    assert exc_info.value.code == "SELECT_NULL_CHEAT"

    with pytest.raises(RecoverableToolError) as cte_exc:
        check_select_null_cheat(
            "WITH fake AS (SELECT NULL AS cost) SELECT cost FROM fake",
            "mysql",
            [{"cost": None}],
        )
    assert cte_exc.value.code == "SELECT_NULL_CHEAT"

    with pytest.raises(RecoverableToolError) as dual_exc:
        check_select_null_cheat("SELECT NULL AS cost FROM DUAL", "mysql", [{"cost": None}])
    assert dual_exc.value.code == "SELECT_NULL_CHEAT"

    # Real table aggregate returning NULL on 0 matching rows MUST pass.
    check_select_null_cheat(
        "SELECT SUM(cost) AS cost FROM fact_ads WHERE stat_date = '2026-07-01'",
        "mysql",
        [{"cost": None}],
    )
    # Non-null values and empty results MUST pass.
    check_select_null_cheat("SELECT 1 AS ok", "mysql", [{"ok": 1}])
    check_select_null_cheat("SELECT NULL AS cost", "mysql", [])


def test_build_zero_row_probes_extracts_top_level_predicates_and_unwraps_rls() -> None:
    sql = (
        "SELECT project_id, SUM(cost) FROM db.fact_ads "
        "WHERE project_id = 5 AND country_code = 'indonesia' "
        "AND stat_date BETWEEN '2026-07-01' AND '2026-07-07' "
        "AND channel = 'google' "
        "GROUP BY project_id"
    )
    probes = build_zero_row_probes(sql, "mysql", max_probes=3)
    assert len(probes) == 3
    assert [p.predicate_sql for p in probes] == [
        "project_id = 5",
        "country_code = 'indonesia'",
        "stat_date BETWEEN '2026-07-01' AND '2026-07-07'",
    ]
    assert all(p.probe_sql.startswith("SELECT 1 FROM db.fact_ads WHERE ") for p in probes)
    assert all(p.probe_sql.endswith("LIMIT 1") for p in probes)

    rls_sql = (
        "SELECT f.country_code FROM "
        "(SELECT country_code, project_id FROM db.fact_ads WHERE project_id IN (5)) AS f "
        "WHERE f.country_code = 'indonesia' AND (f.project_id = 5 OR f.project_id = 8)"
    )
    rls_probes = build_zero_row_probes(rls_sql, "mysql")
    assert len(rls_probes) == 1
    assert rls_probes[0].predicate_sql == "f.country_code = 'indonesia'"
    assert "FROM db.fact_ads AS f" in rls_probes[0].probe_sql

    join_sql = (
        "SELECT a.id FROM fact_a AS a JOIN dim_b AS b ON a.id = b.id "
        "WHERE a.country IN ('US', 'ID') AND a.id = b.id "
        "AND b.tier = 'gold' AND a.id IN (SELECT id FROM other_tbl) "
        "AND unqualified_col = 1"
    )
    join_probes = build_zero_row_probes(join_sql, "mysql")
    assert [p.predicate_sql for p in join_probes] == [
        "a.country IN ('US', 'ID')",
        "b.tier = 'gold'",
    ]
    assert "FROM fact_a AS a" in join_probes[0].probe_sql
    assert "FROM dim_b AS b" in join_probes[1].probe_sql
    assert (
        build_zero_row_probes("WITH c AS (SELECT 1 AS x) SELECT x FROM c WHERE x = 1", "mysql")
        == []
    )


def test_verify_answer_numbers_accepts_grounded_values_and_derivations(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_report",
        columns=("day", "cost", "ctr"),
        rows=[
            {"day": "2026-12-17", "cost": 80.0, "ctr": 0.0119},
            {"day": "2026-12-18", "cost": 90.0, "ctr": 0.0200},
            {"day": "2026-12-19", "cost": 11907.52, "ctr": 0.0150},
        ],
        source_kind="warehouse",
    )
    answer = (
        "## 1. 核心数据汇总（v3.5.1，UTC+8）\n"
        "1. 2026-12-18 至 2026年12月19日（近7天，project_id = 5，Top 5，D0-D30 留存）：\n"
        "2、单日精确消耗为 $11,907.52（约 1.19万），首日点击率 1.2%，"
        "次日消耗环比变化 +12.5%（净增 10），总消耗合计 12,077.52。\n"
        "（1）第1名表现见对象 obj_report。\n"
    )
    report = verify_answer_numbers(answer, [meta], store)
    assert report.passed is True
    assert report.ungrounded_numbers == ()
    assert report.ungrounded_tokens == ()
    assert len(report.matched) >= 5


def test_verify_answer_numbers_catches_fabricated_numbers_and_fallback_is_grounded(
    tmp_path: Path,
) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_spend",
        columns=("country", "cost"),
        rows=[
            {"country": "US", "cost": 10000.0},
            {"country": "ID", "cost": 1907.52},
        ],
        source_kind="warehouse",
    )
    hallucinated = "本期总消耗为 18,500.00 美元，其中 ID 4500 占比 42.5%。"
    report = verify_answer_numbers(hallucinated, [meta], store)
    assert report.passed is False
    assert 18500.0 in report.ungrounded_numbers
    assert 4500.0 in report.ungrounded_numbers
    assert 42.5 in report.ungrounded_numbers
    assert "18,500.00" in report.ungrounded_tokens

    fallback = format_grounded_fallback_summary([meta], store, max_rows=10)
    assert "10000.0" in fallback
    assert "1907.52" in fallback
    fallback_check = verify_answer_numbers(fallback, [meta], store)
    assert fallback_check.passed is True


def test_verify_answer_numbers_large_table_adjacent_and_extremes_cap(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    rows = [{"idx": i, "cost": float(100 + i * 10)} for i in range(150)]
    meta = store.write_rows("obj_big", columns=("idx", "cost"), rows=rows, source_kind="warehouse")

    # Adjacent delta is 10, min-to-max delta is 1490, hallucinated 99999 must fail.
    ok_report = verify_answer_numbers("相邻增幅 10，极差 1,490。", [meta], store)
    assert ok_report.passed is True

    bad_report = verify_answer_numbers("异常虚构值 99,999。", [meta], store)
    assert bad_report.passed is False
    assert bad_report.ungrounded_numbers == (99999.0,)


def test_verify_answer_numbers_edge_cases_and_fallback_variants(tmp_path: Path) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "obj_ratio",
        columns=("segment", "amount"),
        rows=[
            {"segment": "A", "amount": 100.0},
            {"segment": "B", "amount": 300.0},
        ],
        source_kind="warehouse",
    )
    # Ratio to SUM (25%, 75%), column AVG (200), range dash (100-300), and negative change (-66.67%)
    ok = verify_answer_numbers(
        "均值 200，区间 100-300，A 占比 25%，B 占比 75%，回落 -66.67%。",
        [meta],
        store,
    )
    assert ok.passed is True

    # Trailing English period and leading multi-digit Chinese list numbers must still be caught.
    en_bad = verify_answer_numbers("Total cost is 18500.", [meta], store)
    assert en_bad.passed is False
    assert en_bad.ungrounded_numbers == (18500.0,)

    cn_lead_bad = verify_answer_numbers("18500、100、300 为分项金额。", [meta], store)
    assert cn_lead_bad.passed is False
    assert cn_lead_bad.ungrounded_numbers == (18500.0,)

    # Text without metric numbers passes even with empty objects; ungrounded number fails.
    assert verify_answer_numbers("2026-12-18 暂无数据（v1.0）。", [], store).passed is True
    assert verify_answer_numbers("总消耗 500。", [], store).passed is False

    # Fallback summary variants: empty objects, 0-row object, and truncated multi-row object.
    assert format_grounded_fallback_summary([], store) == "暂无可用查询结果数据。"
    empty_meta = store.write_rows("obj_zero", columns=("x",), rows=[], source_kind="warehouse")
    assert "空结果" in format_grounded_fallback_summary([empty_meta], store)
    trunc = format_grounded_fallback_summary([meta], store, max_rows=1)
    assert "已截断" in trunc
    assert verify_answer_numbers(trunc, [meta], store).passed is True


def test_verify_answer_numbers_catches_scale_currency_pp_and_double_sign_bypasses(
    tmp_path: Path,
) -> None:
    store = ParquetStore(tmp_path / "objects")
    meta = store.write_rows(
        "report-999",
        columns=("day", "cost", "ctr"),
        rows=[
            {"day": "2026-12-17", "cost": 100.0, "ctr": 0.0119},
            {"day": "2026-12-18", "cost": 110.0, "ctr": 0.0200},
        ],
        source_kind="warehouse",
    )

    for fabricated in (
        "总消耗为 18.5k 美元",
        "总消耗为 2.5m 美元",
        "总消耗为 18500USD",
        "总消耗为 18500RMB",
        "总消耗为 18500CNY",
        "总消耗为 18.5kUSD",
        "转化率上升 42.5pp",
        "转化率上升 42.5pct",
        "偏差 +-18500",
        "净变化 -$18,500",
        "净变化 $-18,500",
        "US-18500 为虚构值",
        "区间 100-999",
    ):
        report = verify_answer_numbers(fabricated, [meta], store)
        assert report.passed is False, f"Expected fabricated text to fail: {fabricated}"
        assert len(report.ungrounded_numbers) >= 1

    # Grounded equivalents with attached currency, pp delta, and currency+sign pass cleanly.
    ok = verify_answer_numbers(
        "首日 100USD，次日 110CNY，差额 -$10（$-10），点击率提升 0.81pp，对象 obj_id=report-999。",
        [meta],
        store,
    )
    assert ok.passed is True

    # Hyphenated obj_id in fallback summary must stay self-grounded.
    fallback = format_grounded_fallback_summary([meta], store)
    assert "### 数据对象: report-999" in fallback
    assert verify_answer_numbers(fallback, [meta], store).passed is True


def test_build_zero_row_probes_preserve_columns_passes_partition_guardrails() -> None:
    sql = (
        "SELECT project_id, SUM(cost) AS total_cost FROM db.fact_ads "
        "WHERE project_id = 5 AND country_code = 'indonesia' "
        "AND stat_date >= '2026-07-01' AND stat_date <= '2026-07-07' "
        "GROUP BY project_id"
    )
    probes = build_zero_row_probes(
        sql, "mysql", max_probes=3, preserve_columns=frozenset({"stat_date"})
    )
    assert len(probes) == 3
    assert [p.predicate_sql for p in probes] == [
        "project_id = 5",
        "country_code = 'indonesia'",
        "stat_date >= '2026-07-01' AND stat_date <= '2026-07-07'",
    ]

    user_ctx = UserContext(
        user_id="u1",
        dept_id="d1",
        table_grants={
            "db.fact_ads": TableGrant(
                allowed_columns=frozenset({"project_id", "country_code", "stat_date", "cost"}),
                row_filters=(RowFilter(column="project_id", op="eq", values=(5,)),),
            )
        },
    )
    ctx = GuardrailContext(
        dialect="mysql",
        user_context=user_ctx,
        visible_tables=frozenset({"db.fact_ads"}),
        table_specs={
            "db.fact_ads": TableGuardrailSpec(
                table_fqn="db.fact_ads",
                table_role="fact",
                partition_column="stat_date",
                max_partition_span_days=30,
                column_additivity={"cost": Additivity.ADDITIVE},
            )
        },
    )
    for probe in probes:
        result = validate_and_rewrite_sql(probe.probe_sql, ctx)
        assert "LIMIT 1" in result.safe_sql
        assert result.rewritten_rls is True
