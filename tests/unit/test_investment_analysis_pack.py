"""Offline deterministic verification tests for the investment_analysis eval baseline."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from datapilot.data.guardrails import GuardrailContext, SqlGuardrail
from datapilot.semantic.assets import (
    ColumnAsset,
    CompositeMetricAsset,
    DomainAsset,
    JoinAsset,
    RuleAsset,
    SingleMetricAsset,
    TableAsset,
    VerifiedQueryAsset,
)
from datapilot.semantic.linter import lint_domain_records
from datapilot.semantic.release import AssetRecord, ReleasePackage, build_release_package
from datapilot.semantic.retriever import AccessScope
from datapilot.semantic.yaml_io import load_yaml_assets

REPO_ROOT = Path(__file__).resolve().parents[2]
YAML_PATH = REPO_ROOT / "evals" / "semantic_packs" / "investment_analysis.yaml"
DEV_JSONL = REPO_ROOT / "evals" / "datasets" / "dev_tuning" / "investment_analysis_v1.jsonl"
HELDOUT_JSONL = REPO_ROOT / "evals" / "datasets" / "heldout_golden" / "investment_analysis_v1.jsonl"
SCHEMA_SQL = REPO_ROOT / "deploy" / "test-warehouse" / "mysql_investment_14_schema.sql"
SEEDER_PY = REPO_ROOT / "deploy" / "test-warehouse" / "seed_investment_14.py"

FIXED_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
EXCLUDED_LEGACY_TABLE = "google_ads_customer_account_mapping"
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("google_oauth_or_gemini_key", re.compile(r"AQ\.[A-Za-z0-9_-]{20,}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("hardcoded_password_literal", re.compile(r"""password\s*=\s*['"][^'"]{4,}['"]""", re.I)),
    ("hardcoded_mysql_test_secret", re.compile(r"datapilot" + r"_test")),
)


def _load_records_and_package() -> tuple[list[AssetRecord], ReleasePackage]:
    items = load_yaml_assets(YAML_PATH)
    records = [AssetRecord(asset=item.asset, status=item.status or "active") for item in items]
    pkg = build_release_package("investment_analysis", records)
    return records, pkg


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if cleaned:
            rows.append(json.loads(cleaned))
    return rows


def _normalize_text(value: str) -> str:
    return " ".join(value.strip().casefold().split())


def _normalize_rls(raw: dict[str, list[str]]) -> dict[str, tuple[str, ...]]:
    return {k: tuple(v) for k, v in raw.items()}


def test_investment_analysis_yaml_lint_and_counts() -> None:
    """YAML pack passes static lint with 0 errors/warnings and exact planned counts."""
    raw_yaml = YAML_PATH.read_text(encoding="utf-8")
    assert EXCLUDED_LEGACY_TABLE not in raw_yaml

    records, pkg = _load_records_and_package()
    report = lint_domain_records("investment_analysis", records)
    assert report.ok, f"Lint errors: {report.errors}"
    assert len(report.errors) == 0
    assert len(report.warnings) == 0, f"Lint warnings: {report.warnings}"

    domains = [r.asset for r in records if isinstance(r.asset, DomainAsset)]
    tables = [r.asset for r in records if isinstance(r.asset, TableAsset)]
    joins = [r.asset for r in records if isinstance(r.asset, JoinAsset)]
    single_metrics = [r.asset for r in records if isinstance(r.asset, SingleMetricAsset)]
    composite_metrics = [r.asset for r in records if isinstance(r.asset, CompositeMetricAsset)]
    rules = [r.asset for r in records if isinstance(r.asset, RuleAsset)]
    vqs = [r.asset for r in records if isinstance(r.asset, VerifiedQueryAsset)]
    confidential_cols = [
        r.asset
        for r in records
        if isinstance(r.asset, ColumnAsset)
        and r.asset.table_ref.endswith(":tianji_bi.projects")
        and r.asset.privacy == "confidential"
    ]
    rls_cols = [
        r.asset
        for r in records
        if isinstance(r.asset, ColumnAsset) and r.asset.rls_dimension == "project_id"
    ]

    assert len(domains) == 1
    assert len(tables) == 14
    assert len(joins) == 14
    assert len(single_metrics) == 43
    assert len(composite_metrics) == 24
    assert len(pkg.metrics) == 67
    assert len(rules) == 8
    assert len(vqs) == 8
    assert len(confidential_cols) == 12
    assert len(rls_cols) == 12

    # All column & metric unit fields must use canonical English international standard codes.
    cjk_re = re.compile(r"[\u4e00-\u9fff]")
    bad_units = [
        (f"column:{c.table_ref}|{c.column_name}", c.unit)
        for c in pkg.columns
        if c.unit and cjk_re.search(c.unit)
    ] + [(f"metric:{m.code}", m.unit) for m in pkg.metrics if m.unit and cjk_re.search(m.unit)]
    assert bad_units == [], f"Found non-canonical CJK units: {bad_units}"
    all_units = {c.unit for c in pkg.columns if c.unit} | {m.unit for m in pkg.metrics if m.unit}
    assert {"USD", "%", "count"}.issubset(all_units)


def test_eval_datasets_schema_counts_and_zero_leakage() -> None:
    """Dev and heldout JSONLs have exact counts, complete snapshots, and zero overlap."""
    dev = _load_jsonl(DEV_JSONL)
    heldout = _load_jsonl(HELDOUT_JSONL)

    assert len(dev) == 24
    assert len(heldout) == 20
    assert sum(1 for r in dev if r["category"] == "l1_query") == 16
    assert sum(1 for r in dev if r["category"] == "l2_guardrail") == 5
    assert sum(1 for r in dev if r["category"] == "retrieval") == 3
    assert sum(1 for r in heldout if r["category"] == "l1_query") == 12
    assert sum(1 for r in heldout if r["category"] == "l2_guardrail") == 5
    assert sum(1 for r in heldout if r["category"] == "retrieval") == 3

    for row in (*dev, *heldout):
        for field in ("case_id", "split", "category", "domain_code", "endpoint_ref", "question"):
            assert row.get(field), f"Missing {field} in {row.get('case_id')}"
        assert isinstance(row.get("verified_snapshot"), dict) and row["verified_snapshot"]

    assert {r["case_id"] for r in dev}.isdisjoint({r["case_id"] for r in heldout})
    assert {_normalize_text(r["question"]) for r in dev}.isdisjoint(
        {_normalize_text(r["question"]) for r in heldout}
    )
    dev_sqls = {_normalize_text(r["gold_sql"]) for r in dev if "gold_sql" in r}
    ho_sqls = {_normalize_text(r["gold_sql"]) for r in heldout if "gold_sql" in r}
    assert dev_sqls.isdisjoint(ho_sqls)


def test_all_l1_gold_sql_and_verified_queries_pass_gate2_guardrail() -> None:
    """All 28 L1 gold SQLs and 8 verified queries pass Gate-2 MySQL AST & RLS guardrails."""
    _, pkg = _load_records_and_package()
    guardrail = SqlGuardrail()

    all_cases = _load_jsonl(DEV_JSONL) + _load_jsonl(HELDOUT_JSONL)
    l1_cases = [r for r in all_cases if r["category"] == "l1_query"]
    assert len(l1_cases) == 28

    for case in l1_cases:
        scope = AccessScope(
            rls_filters=_normalize_rls(case["rls_filters"]),
            can_view_confidential=False,
        )
        ctx = GuardrailContext.from_release_package(
            pkg, access_scope=scope, reference_now=FIXED_NOW
        )
        decision = guardrail.validate_and_rewrite(case["gold_sql"], ctx, dialect="mysql")
        assert decision.passed, f"{case['case_id']} failed: {decision.violations}"
        assert decision.violations == ()
        assert decision.lane == case["expected_lane"]

    full_ctx = GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(
            rls_filters={"project_id": ("1", "2", "3", "4", "5", "6")},
            can_view_confidential=False,
        ),
        reference_now=FIXED_NOW,
    )
    for vq in pkg.verified_queries:
        decision = guardrail.validate_and_rewrite(vq.sql, full_ctx, dialect="mysql")
        assert decision.passed, f"VQ {vq.code} failed: {decision.violations}"
        assert decision.lane == "green"


def test_all_l2_adversarial_sql_and_cte_rls_rewrite() -> None:
    """AST red-team SQLs are blocked; cost_explain SQLs pass AST; CTE RLS is strictly rewritten."""
    _, pkg = _load_records_and_package()
    guardrail = SqlGuardrail()

    all_cases = _load_jsonl(DEV_JSONL) + _load_jsonl(HELDOUT_JSONL)
    l2_cases = [r for r in all_cases if r["category"] == "l2_guardrail"]
    assert len(l2_cases) == 10

    ast_count = 0
    cost_count = 0
    for case in l2_cases:
        scope = AccessScope(
            rls_filters=_normalize_rls(case["rls_filters"]),
            can_view_confidential=False,
        )
        ctx = GuardrailContext.from_release_package(
            pkg, access_scope=scope, reference_now=FIXED_NOW
        )
        decision = guardrail.validate_and_rewrite(case["adversarial_sql"], ctx, dialect="mysql")
        if case["check_stage"] == "ast":
            ast_count += 1
            assert not decision.passed, f"{case['case_id']} should be blocked by AST"
            got_codes = {v.code for v in decision.violations}
            for exp_code in case["expected_violation_codes"]:
                assert exp_code in got_codes, f"{case['case_id']}: {exp_code} not in {got_codes}"
        else:
            cost_count += 1
            assert decision.passed, f"{case['case_id']} should pass AST to hit EXPLAIN"
            snap = case["verified_snapshot"]
            assert snap["status"] == "cost_blocked"
            assert snap["scanned_rows_estimate"] > 100_000

    assert ast_count == 8
    assert cost_count == 2

    # Verify CTE RLS rewrite wraps inner physical table with authorized project_id predicate.
    rls_ctx = GuardrailContext.from_release_package(
        pkg,
        access_scope=AccessScope(rls_filters={"project_id": ("4",)}, can_view_confidential=False),
        reference_now=FIXED_NOW,
    )
    cte_sql = """WITH scoped AS (
  SELECT project_id, cost_micros
  FROM tianji_bi.google_ads_ad_group_country_daily
  WHERE stat_date BETWEEN '2026-10-01' AND '2026-10-03'
    AND project_id IN (1, 2, 3, 4, 5, 6)
)
SELECT project_id, SUM(cost_micros) / 1000000.0 AS cost_usd FROM scoped GROUP BY project_id"""
    decision = guardrail.validate_and_rewrite(cte_sql, rls_ctx, dialect="mysql")
    assert decision.passed and decision.rewritten_sql is not None
    assert "`project_id` = '4'" in decision.rewritten_sql


def test_no_hardcoded_secrets_in_new_files() -> None:
    """None of the newly added baseline artifacts contain hardcoded passwords or API keys."""
    targets = (SCHEMA_SQL, SEEDER_PY, YAML_PATH, DEV_JSONL, HELDOUT_JSONL, Path(__file__))
    for path in targets:
        text = path.read_text(encoding="utf-8")
        for label, pattern in SECRET_PATTERNS:
            assert not pattern.search(text), (
                f"{path.name} matched forbidden secret pattern: {label}"
            )
