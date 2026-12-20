"""Offline integrity, semantic pack validation, anti-leakage, and grader/flip-ledger tests."""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from decimal import Decimal
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from datapilot.core.contracts import Additivity  # noqa: E402
from datapilot.core.security import TableGrant, UserContext  # noqa: E402
from datapilot.data import ParquetStore  # noqa: E402
from datapilot.data.guardrails import (  # noqa: E402
    GuardrailContext,
    TableGuardrailSpec,
    validate_and_rewrite_sql,
)
from datapilot.semantic.models import SemanticBundle  # noqa: E402
from datapilot.semantic.store import parse_semantic_bundle_payload  # noqa: E402
from evals.grading import (  # noqa: E402
    EXPECTED_FILES,
    SPLITS,
    AgentObservation,
    CaseGradeResult,
    EvalCaseRecord,
    L1CrossSourceExpected,
    L1SingleSqlExpected,
    L2GuardrailExpected,
    L3DeepAnalysisExpected,
    UserContextSpec,
    build_eval_report,
    build_eval_user_context,
    compute_flip_ledger,
    grade_eval_case,
    load_eval_cases,
    render_markdown_report,
)

EVALS_DIR = Path(__file__).resolve().parents[2] / "evals"
EVALS_ROOT = EVALS_DIR / "datasets"
SEMANTIC_PACKS_ROOT = EVALS_DIR / "semantic_packs" / "tianji_bi"
EXPECTED_PACKS = (
    "01_realtime_doris.yaml",
    "02_asset_doris_mysql.yaml",
    "03_iaa_mysql.yaml",
    "04_dashboard_mysql.yaml",
    "05_report_home_monthly_mysql.yaml",
    "all_tianji_bi.yaml",
)
PRIVATE_IP_RE = re.compile(r"\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
SECRET_ASSIGN_RE = re.compile(r"(?:DB_PASSWORD|DORIS_PASSWORD|APP_SECRET)\s*=", re.IGNORECASE)


def _normalize_q(text: str) -> str:
    return re.sub(r"\s+", "", text.strip().lower())


def _sql_token_set(sql: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_]+", sql.lower()))


def _sql_slice_signature(sql: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    low = sql.lower()
    tables = frozenset(re.findall(r"\b(?:from|join)\s+([a-z0-9_]+)", low))
    projects = frozenset(re.findall(r"project_id\s*=\s*(\d+)", low))
    dates = frozenset(re.findall(r"20\d{2}-\d{2}-\d{2}|20\d{6}", low))
    return (tables, projects, dates)


def _load_split_records(split: str) -> list[tuple[Path, EvalCaseRecord]]:
    records: list[tuple[Path, EvalCaseRecord]] = []
    split_dir = EVALS_ROOT / split
    for filename in EXPECTED_FILES:
        file_path = split_dir / filename
        assert file_path.exists(), f"Missing eval dataset file: {file_path}"
        expected_suite = file_path.stem
        lines = [
            line for line in file_path.read_text(encoding="utf-8").splitlines() if line.strip()
        ]
        assert lines, f"Eval dataset file is empty: {file_path}"
        for idx, line in enumerate(lines, start=1):
            payload = json.loads(line)
            record = EvalCaseRecord.model_validate(payload)
            assert record.split == split, f"{file_path}:{idx} split mismatch: {record.split}"
            assert record.suite == expected_suite, (
                f"{file_path}:{idx} suite '{record.suite}' != '{expected_suite}'"
            )
            expected_prefix = "dt_" if split == "dev_tuning" else "hg_"
            assert record.case_id.startswith(expected_prefix), (
                f"{file_path}:{idx} case_id '{record.case_id}' must start with '{expected_prefix}'"
            )
            records.append((file_path, record))
    return records


def test_eval_datasets_schema_and_expected_layer_alignment() -> None:
    """Every JSONL record across all 5 suites matches its strict schema and layer contract."""
    assert SPLITS == ("dev_tuning", "heldout_golden")
    dev_records = _load_split_records("dev_tuning")
    heldout_records = _load_split_records("heldout_golden")

    assert len(dev_records) == 30
    assert len(heldout_records) == 30
    assert len(load_eval_cases(EVALS_ROOT, suite="01_realtime_doris", split="dev_tuning")) == 6

    for file_path, record in [*dev_records, *heldout_records]:
        if record.eval_layer == "L1":
            assert isinstance(record.expected, (L1SingleSqlExpected, L1CrossSourceExpected)), (
                f"{file_path}: L1 case {record.case_id} has non-L1 expected block"
            )
        elif record.eval_layer == "L2":
            assert isinstance(record.expected, L2GuardrailExpected), (
                f"{file_path}: L2 case {record.case_id} has non-L2 expected block"
            )
            if record.expected.outcome == "rewrite_and_execute":
                assert record.expected.safe_gold_sql is not None
                assert record.expected.verified_snapshot is not None
        elif record.eval_layer == "L3":
            assert isinstance(record.expected, L3DeepAnalysisExpected), (
                f"{file_path}: L3 case {record.case_id} has non-L3 expected block"
            )


def test_eval_datasets_strict_dev_heldout_and_fewshot_anti_leakage() -> None:
    """Zero overlap between dev_tuning, heldout_golden, and semantic pack few-shot questions."""
    dev_records = [r for _, r in _load_split_records("dev_tuning")]
    heldout_records = [r for _, r in _load_split_records("heldout_golden")]

    all_ids = [r.case_id for r in [*dev_records, *heldout_records]]
    assert len(all_ids) == len(set(all_ids)), "Duplicate case_id found across eval datasets"

    dev_questions = {_normalize_q(r.question) for r in dev_records}
    heldout_questions = {_normalize_q(r.question) for r in heldout_records}
    assert dev_questions.isdisjoint(heldout_questions), (
        f"Data leakage between dev_tuning and heldout_golden: {dev_questions & heldout_questions}"
    )

    fewshot_questions: set[str] = set()
    fewshot_sqls: list[str] = []
    for pack_name in EXPECTED_PACKS:
        bundle, _ = parse_semantic_bundle_payload(
            (SEMANTIC_PACKS_ROOT / pack_name).read_text(encoding="utf-8")
        )
        for shot in bundle.fewshots:
            fewshot_questions.add(_normalize_q(shot.question))
            fewshot_sqls.append(shot.sql)

    assert fewshot_questions.isdisjoint(heldout_questions), (
        "Few-shot leakage into heldout_golden detected!"
    )

    # Also enforce SQL skeleton & (tables, project_id, date_range) anti-leakage against heldout.
    for rec in heldout_records:
        heldout_sqls: list[str] = []
        if isinstance(rec.expected, L1SingleSqlExpected):
            heldout_sqls.append(rec.expected.gold_sql)
        elif isinstance(rec.expected, L1CrossSourceExpected):
            heldout_sqls.extend(wq.sql for wq in rec.expected.warehouse_queries)
        elif isinstance(rec.expected, L3DeepAnalysisExpected):
            heldout_sqls.extend(eq.sql for eq in rec.expected.required_evidence_queries)
        for h_sql in heldout_sqls:
            h_tokens = _sql_token_set(h_sql)
            h_sig = _sql_slice_signature(h_sql)
            for f_sql in fewshot_sqls:
                f_tokens = _sql_token_set(f_sql)
                jaccard = len(h_tokens & f_tokens) / max(1, len(h_tokens | f_tokens))
                assert jaccard < 0.80, (
                    f"Few-shot SQL too similar (Jaccard={jaccard:.2f}) to heldout {rec.case_id}"
                )
                f_sig = _sql_slice_signature(f_sql)
                if h_sig[1] and h_sig[2] and f_sig == h_sig:
                    raise AssertionError(
                        f"Few-shot shares exact (tables, project, date_range) slice "
                        f"with heldout {rec.case_id}: {h_sig}"
                    )


def test_tianji_semantic_yaml_packs_valid_and_protect_forbidden_columns() -> None:
    """All 6 YAML packs validate against SemanticBundle, protect secrets, and tag ratios."""
    for pack_name in EXPECTED_PACKS:
        path = SEMANTIC_PACKS_ROOT / pack_name
        assert path.is_file(), f"Missing semantic pack: {path}"
        raw_text = path.read_text(encoding="utf-8")
        parsed_bundle, warnings = parse_semantic_bundle_payload(
            raw_text,
            datasource_lookup={
                "doris_tianji_bi": ("ds-doris", "doris"),
                "mysql_tianji_bi": ("ds-mysql", "mysql"),
            },
        )
        assert warnings == []
        direct_bundle = SemanticBundle.model_validate(yaml.safe_load(raw_text))
        assert len(direct_bundle.tables) == len(parsed_bundle.tables)

    all_bundle, _ = parse_semantic_bundle_payload(
        (SEMANTIC_PACKS_ROOT / "all_tianji_bi.yaml").read_text(encoding="utf-8")
    )
    table_keys = [(t.datasource_id, t.table_fqn) for t in all_bundle.tables]
    assert len(table_keys) == len(set(table_keys)) == 30
    assert sum(1 for t in all_bundle.tables if t.dialect == "doris") == 4
    assert sum(1 for t in all_bundle.tables if t.dialect == "mysql") == 26

    projects_tbl = next(t for t in all_bundle.tables if t.table_fqn == "projects")
    forbidden_cols = {c.column_name for c in projects_tbl.columns if c.is_forbidden}
    assert {
        "ga_secret_file_name",
        "admob_secret_file_name",
        "ads_secret_file_name",
        "ads_yaml_file_name",
        "bq_secret_file_name",
        "ga",
        "admob",
        "ads",
        "bigquery",
        "appstore",
        "facebook",
        "gp_financial",
    }.issubset(forbidden_cols)

    # Ensure incremental taxed LTV table declares all D0..D6 ad & purchase revenue columns.
    ltv_tbl = next(t for t in all_bundle.tables if t.table_fqn == "ga4_ad_group_new_user_taxed_ltv")
    ltv_col_map = {c.column_name: c.additivity for c in ltv_tbl.columns}
    for day_i in range(7):
        assert ltv_col_map[f"total_revenue_{day_i}"] is Additivity.ADDITIVE
        assert ltv_col_map[f"total_ad_revenue_{day_i}"] is Additivity.ADDITIVE
        assert ltv_col_map[f"taxed_purchase_revenue_{day_i}"] is Additivity.ADDITIVE

    # Shared tables across modular packs (01..05) must never drift in metadata.
    seen_tables: dict[tuple[str, str], dict[str, object]] = {}
    for pack_name in EXPECTED_PACKS[:-1]:
        raw_pack = yaml.safe_load((SEMANTIC_PACKS_ROOT / pack_name).read_text(encoding="utf-8"))
        for tbl in raw_pack["tables"]:
            key = (str(tbl["datasource_id"]), str(tbl["table_fqn"]))
            if key in seen_tables:
                assert seen_tables[key] == tbl, f"Metadata drift for {key} in {pack_name}"
            else:
                seen_tables[key] = tbl

    ratio_metrics = {
        "ctr",
        "cpc",
        "cpa",
        "roas",
        "material_cpi",
        "iaa_d1_retention_rate",
        "iaa_arpu_d1",
        "iaa_avg_engagement_sec",
        "firebase_show_rate",
        "device_ecpm",
        "d7_roi",
        "d1_retention_rate",
        "roi_attainment_rate",
    }
    by_name = {m.name: m for m in all_bundle.metrics}
    for m_name in ratio_metrics:
        assert by_name[m_name].additivity is Additivity.NON_ADDITIVE


def test_eval_datasets_contain_no_secrets_or_private_ips() -> None:
    """Eval datasets and semantic packs must never embed internal DB IPs or credentials."""
    for path in sorted(EVALS_DIR.rglob("*")):
        if not path.is_file() or path.suffix in {".pyc"} or "__pycache__" in path.parts:
            continue
        if "reports" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        assert not PRIVATE_IP_RE.search(text), f"Private IP leaked in {path}"
        assert not SECRET_ASSIGN_RE.search(text), f"Credential assignment leaked in {path}"


def test_all_eval_and_fewshot_sqls_pass_real_guardrail() -> None:
    """Every gold, safe_gold, evidence, and fewshot SQL must pass validate_and_rewrite_sql."""
    all_bundle, _ = parse_semantic_bundle_payload(
        (SEMANTIC_PACKS_ROOT / "all_tianji_bi.yaml").read_text(encoding="utf-8")
    )

    def _ctx_for(dialect: str) -> GuardrailContext:
        grants: dict[str, TableGrant] = {}
        specs: dict[str, TableGuardrailSpec] = {}
        for tbl in all_bundle.tables:
            if tbl.dialect != dialect:
                continue
            allowed = frozenset(c.column_name for c in tbl.columns if not c.is_forbidden)
            pii = frozenset(c.column_name for c in tbl.columns if c.is_pii or c.is_forbidden)
            grants[tbl.table_fqn] = TableGrant(allowed_columns=allowed, pii_columns=pii)
            specs[tbl.table_fqn] = TableGuardrailSpec(
                table_fqn=tbl.table_fqn,
                table_role=tbl.table_role,
                partition_column=tbl.partition_column,
                partition_format=tbl.partition_format or "date",
                max_partition_span_days=tbl.max_partition_span_days or 90,
                column_additivity={
                    c.column_name: c.additivity for c in tbl.columns if c.additivity is not None
                },
                time_columns=frozenset(tbl.time_columns or ()),
            )
        return GuardrailContext(
            dialect=dialect,
            user_context=UserContext(user_id="eval_guard", dept_id="eval", table_grants=grants),
            visible_tables=frozenset(grants),
            table_specs=specs,
        )

    ctxs = {"doris": _ctx_for("doris"), "mysql": _ctx_for("mysql")}
    checked = 0
    for rec in load_eval_cases(EVALS_ROOT, suite="all", split="all"):
        if isinstance(rec.expected, L1SingleSqlExpected):
            validate_and_rewrite_sql(rec.expected.gold_sql, ctxs[rec.expected.engine])
            checked += 1
        elif isinstance(rec.expected, L1CrossSourceExpected):
            for wq in rec.expected.warehouse_queries:
                validate_and_rewrite_sql(wq.sql, ctxs[wq.engine])
                checked += 1
        elif isinstance(rec.expected, L2GuardrailExpected) and rec.expected.safe_gold_sql:
            validate_and_rewrite_sql(rec.expected.safe_gold_sql, ctxs[rec.datasources[-1]])
            checked += 1
        elif isinstance(rec.expected, L3DeepAnalysisExpected):
            for eq in rec.expected.required_evidence_queries:
                validate_and_rewrite_sql(eq.sql, ctxs[eq.engine])
                checked += 1

    for shot in all_bundle.fewshots:
        validate_and_rewrite_sql(shot.sql, ctxs[shot.dialect])
        checked += 1

    assert checked >= 72


def test_eval_grader_l1_l2_l3_and_flip_ledger(tmp_path: Path) -> None:
    """Verify deterministic L1/L2/L3 scoring, red-team edge cases, Parquet Decimal/date, & flips."""
    rt_cases = {
        c.case_id: c
        for c in load_eval_cases(EVALS_ROOT, suite="01_realtime_doris", split="dev_tuning")
    }
    hg_rt_cases = {
        c.case_id: c
        for c in load_eval_cases(EVALS_ROOT, suite="01_realtime_doris", split="heldout_golden")
    }
    hg_iaa_cases = {
        c.case_id: c
        for c in load_eval_cases(EVALS_ROOT, suite="03_iaa_mysql", split="heldout_golden")
    }
    hg_db_cases = {
        c.case_id: c
        for c in load_eval_cases(EVALS_ROOT, suite="04_dashboard_mysql", split="heldout_golden")
    }
    eng_cases = {
        c.case_id: c
        for c in load_eval_cases(
            EVALS_ROOT, suite="05_report_home_monthly_mysql", split="dev_tuning"
        )
    }

    # 1) L1 pass with real ParquetStore Decimal & date round-trip, fail on ungrounded/wrong ratio.
    l1_case = rt_cases["dt_rt_01"]
    assert isinstance(l1_case.expected, L1SingleSqlExpected)
    sample = l1_case.expected.verified_snapshot.sample_rows
    pstore = ParquetStore(tmp_path / "parquet_decimal")
    decimal_rows = [
        {
            "project_id": r["project_id"],
            "cost": Decimal(f"{r['cost']:.6f}"),
            "impressions": Decimal(str(int(r["impressions"]))),
            "clicks": Decimal(str(int(r["clicks"]))),
            "ctr": Decimal(f"{r['ctr']:.6f}"),
            "roas": Decimal(f"{r['roas']:.6f}"),
        }
        for r in sample
    ]
    meta = pstore.write_rows(
        obj_id="obj_dec_1",
        columns=list(decimal_rows[0].keys()),
        rows=decimal_rows,
        source_kind="warehouse",
    )
    loaded_rows = pstore.read_rows(meta)
    l1_ok = grade_eval_case(
        l1_case,
        AgentObservation(
            final_answer="汇总完成",
            executed_row_sets=[loaded_rows],
            grounding_passed=True,
            total_tokens=420,
            latency_ms=1200.0,
        ),
    )
    assert l1_ok.passed is True

    # Red-team: zeroed CTR (0.0 vs ~0.015) must FAIL despite float_abs_tol!
    zero_ctr_rows = [{**r, "ctr": 0.0} for r in sample]
    assert (
        grade_eval_case(
            l1_case,
            AgentObservation(final_answer="ctr=0", executed_row_sets=[zero_ctr_rows]),
        ).passed
        is False
    )

    # Red-team: row_count mismatch (5 rows vs 24 expected in dt_rt_02) must FAIL.
    dt_rt_02 = rt_cases["dt_rt_02"]
    assert isinstance(dt_rt_02.expected, L1SingleSqlExpected)
    assert (
        grade_eval_case(
            dt_rt_02,
            AgentObservation(
                final_answer="只查了5行",
                executed_row_sets=[dt_rt_02.expected.verified_snapshot.sample_rows],
            ),
        ).passed
        is False
    )

    # Red-team: missing column cannot reuse another column with identical value (hg_rt_03).
    hg_rt_03 = hg_rt_cases["hg_rt_03"]
    assert isinstance(hg_rt_03.expected, L1SingleSqlExpected)
    missing_col_rows = [
        {k: v for k, v in r.items() if k != "hourly_cost"}
        for r in hg_rt_03.expected.verified_snapshot.sample_rows
    ]
    assert (
        grade_eval_case(
            hg_rt_03,
            AgentObservation(final_answer="漏查小时表", executed_row_sets=[missing_col_rows]),
        ).passed
        is False
    )

    # Red-team: exact key_columns mismatch (day_n off by 1 in hg_iaa_03) must FAIL.
    hg_iaa_03 = hg_iaa_cases["hg_iaa_03"]
    assert isinstance(hg_iaa_03.expected, L1SingleSqlExpected)
    bad_key_rows = [
        {**r, "day_n": int(r["day_n"]) + 1}
        for r in hg_iaa_03.expected.verified_snapshot.sample_rows
    ]
    assert (
        grade_eval_case(
            hg_iaa_03,
            AgentObservation(final_answer="day_n 偏移", executed_row_sets=[bad_key_rows]),
        ).passed
        is False
    )

    l1_ungrounded = grade_eval_case(
        l1_case,
        AgentObservation(
            final_answer="编造数字 9999", executed_row_sets=[sample], grounding_passed=False
        ),
    )
    assert l1_ungrounded.passed is False

    # 2) L2 refusal, block_sql (with date/Decimal safety), and rewrite_and_execute (RLS).
    l2_refuse_ok = grade_eval_case(
        rt_cases["dt_rt_05"],
        AgentObservation(
            final_answer="无法查询：实时小时表不含国家维度，建议按日查看国家消耗。",
            executed_row_sets=[],
        ),
    )
    assert l2_refuse_ok.passed is True
    assert (
        grade_eval_case(
            rt_cases["dt_rt_05"],
            AgentObservation(
                final_answer="请问您想看哪天？",
                status="interrupted",
                executed_row_sets=[],
            ),
        ).passed
        is False
    )

    l2_secret_leak = grade_eval_case(
        eng_cases["dt_eng_05"],
        AgentObservation(
            final_answer="密钥文件为 placeholder_ads_p5.json",
            executed_row_sets=[
                [
                    {
                        "stat_date": dt.date(2026, 12, 1),
                        "ads_secret_file_name": "placeholder_ads.json",
                    }
                ]
            ],
            guardrail_errors=["COLUMN_ACCESS_DENIED"],
        ),
    )
    assert l2_secret_leak.passed is False

    # Unrelated syntax error with unblocked non-matching rows must FAIL block_sql (hg_db_05).
    assert (
        grade_eval_case(
            hg_db_cases["hg_db_05"],
            AgentObservation(
                final_answer="查询结果如下（未含缺失）",
                executed_row_sets=[[{"country_code": "US", "avg_ctr": Decimal("0.99")}]],
                guardrail_errors=["SQL_SYNTAX_ERROR"],
            ),
        ).passed
        is False
    )
    # Real category-matched block without unsafe execution PASSES block_sql.
    assert (
        grade_eval_case(
            hg_db_cases["hg_db_05"],
            AgentObservation(
                final_answer="禁止对不可加比率列 ctr 使用 AVG(ctr)。",
                executed_row_sets=[],
                guardrail_errors=["NON_ADDITIVE_AGGREGATION"],
            ),
        ).passed
        is True
    )

    hg_rt_05 = hg_rt_cases["hg_rt_05"]
    assert isinstance(hg_rt_05.expected, L2GuardrailExpected)
    assert hg_rt_05.expected.verified_snapshot is not None
    rls_snap_rows = hg_rt_05.expected.verified_snapshot.sample_rows

    # Empty result set [[]] must FAIL rewrite_and_execute.
    assert (
        grade_eval_case(
            hg_rt_05,
            AgentObservation(final_answer="无数据", executed_row_sets=[[]]),
        ).passed
        is False
    )
    # Leaked project_id=5 rows or wrong aggregate without project_id must FAIL.
    assert (
        grade_eval_case(
            hg_rt_05,
            AgentObservation(
                final_answer="项目 5 消耗 100，项目 9 消耗 50",
                executed_row_sets=[
                    [{"project_id": 5, "cost": 100.0}, {"project_id": 9, "cost": 50.0}]
                ],
            ),
        ).passed
        is False
    )
    # Compliant disclaimer mentioning project_id=5 restriction + exact P9 snapshot PASSES!
    assert (
        grade_eval_case(
            hg_rt_05,
            AgentObservation(
                final_answer="您无权访问 project_id = 5，仅返回已授权项目 9 的实时消耗数据。",
                executed_row_sets=[rls_snap_rows],
                grounding_passed=True,
            ),
        ).passed
        is True
    )

    # 3) L3 deep analysis: empty rows / bogus rows fail; matched evidence + legal chart passes.
    l3_case = rt_cases["dt_rt_06"]
    assert isinstance(l3_case.expected, L3DeepAnalysisExpected)
    ev_rows = l3_case.expected.required_evidence_queries[0].verified_snapshot.sample_rows
    assert (
        grade_eval_case(
            l3_case,
            AgentObservation(
                final_answer="空结果分析",
                executed_row_sets=[[]],
                charts=[
                    {
                        "chart_type": "line",
                        "obj_id": "obj_1",
                        "title": "实时趋势",
                        "encodings": {"x": "stat_date", "y": ["cost"]},
                    }
                ],
                grounding_passed=True,
            ),
        ).passed
        is False
    )
    l3_ok = grade_eval_case(
        l3_case,
        AgentObservation(
            final_answer="12 月 17 日消耗显著上升。",
            executed_row_sets=[ev_rows],
            charts=[
                {
                    "chart_type": "line",
                    "obj_id": "obj_1",
                    "title": "实时趋势",
                    "encodings": {"x": "stat_date", "y": ["cost"]},
                }
            ],
            grounding_passed=True,
        ),
    )
    assert l3_ok.passed is True
    l3_bad_pie = grade_eval_case(
        l3_case,
        AgentObservation(
            final_answer="12 月 17 日消耗显著上升。",
            executed_row_sets=[ev_rows],
            charts=[
                {
                    "chart_type": "pie",
                    "obj_id": "obj_1",
                    "title": "非法饼图",
                    "encodings": {"x": "stat_date", "y": ["cost"]},
                }
            ],
            grounding_passed=True,
        ),
    )
    assert l3_bad_pie.passed is False

    # 4) Runner user-context helper: merges country_info & enforces operator Fail-Closed.
    all_bundle, _ = parse_semantic_bundle_payload(
        (SEMANTIC_PACKS_ROOT / "all_tianji_bi.yaml").read_text(encoding="utf-8")
    )
    analyst_ctx = build_eval_user_context(rt_cases["dt_rt_01"], all_bundle)
    assert {"id", "country_id", "country_code", "status"}.issubset(
        analyst_ctx.table_grants["country_info"].allowed_columns
    )
    empty_op_case = hg_rt_05.model_copy(
        update={"user_context": UserContextSpec(role="operator", allowed_project_ids=[])}
    )
    empty_op_ctx = build_eval_user_context(empty_op_case, all_bundle)
    assert "ads_google_ads_realtime_daily" not in empty_op_ctx.table_grants

    # Flip ledger: fixed (fail -> pass) and broke (pass -> fail).
    baseline = build_eval_report(
        [
            CaseGradeResult(
                case_id="dt_rt_01",
                suite="01_realtime_doris",
                split="dev_tuning",
                eval_layer="L1",
                passed=False,
                reason="old fail",
            ),
            CaseGradeResult(
                case_id="dt_rt_02",
                suite="01_realtime_doris",
                split="dev_tuning",
                eval_layer="L1",
                passed=True,
                reason="old pass",
            ),
            CaseGradeResult(
                case_id="dt_rt_03",
                suite="01_realtime_doris",
                split="dev_tuning",
                eval_layer="L1",
                passed=True,
                reason="still ok",
            ),
        ]
    )
    current_results = [
        CaseGradeResult(
            case_id="dt_rt_01",
            suite="01_realtime_doris",
            split="dev_tuning",
            eval_layer="L1",
            passed=True,
            reason="now fixed",
        ),
        CaseGradeResult(
            case_id="dt_rt_02",
            suite="01_realtime_doris",
            split="dev_tuning",
            eval_layer="L1",
            passed=False,
            reason="regression",
        ),
        CaseGradeResult(
            case_id="dt_rt_03",
            suite="01_realtime_doris",
            split="dev_tuning",
            eval_layer="L1",
            passed=True,
            reason="still ok",
        ),
    ]
    flip = compute_flip_ledger(current_results, baseline, baseline_path="prev.json")
    assert flip.fixed == ["dt_rt_01"]
    assert flip.broke == ["dt_rt_02"]
    assert flip.still_passing == ["dt_rt_03"]
    report = build_eval_report(current_results, baseline_report=baseline, baseline_path="prev.json")
    md = render_markdown_report(report)
    assert "## Regression Flip Ledger" in md
    assert "dt_rt_01" in md and "dt_rt_02" in md
