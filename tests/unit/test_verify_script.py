"""Unit tests for scripts/verify.py risk classification and evidence cards."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[2]
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify.py"


def _load_verify_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("datapilot_verify", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_classify_path_precedence_and_defaults() -> None:
    """Red takes precedence over green; unmatched paths default to yellow."""
    verify = _load_verify_module()
    rules = verify.load_risk_rules()
    assert verify.classify_path("src/datapilot/data/guardrails/ast.py", rules) == "red"
    assert verify.classify_path(".github/risk-rules.json", rules) == "red"
    assert verify.classify_path("tests/unit/test_smoke.py", rules) == "green"
    assert verify.classify_path("src/datapilot/semantic/store.py", rules) == "yellow"
    assert verify.classify_path("src/datapilot/api/routes/assets.py", rules) == "yellow"

    # Hardened 9 red-zone paths (including guardrail/fixture overrides over ^tests/ green).
    for red_path in (
        "src/datapilot/data/duckdb_executor.py",
        "src/datapilot/data/executor.py",
        "src/datapilot/data/parquet_store.py",
        "src/datapilot/api/deps.py",
        "src/datapilot/api/settings.py",
        "src/datapilot/memory/session_store.py",
        "tests/unit/test_architecture_boundaries.py",
        "tests/conftest.py",
        "scripts/verify.py",
    ):
        assert verify.classify_path(red_path, rules) == "red", red_path


def test_lockfiles_excluded_from_size_warning() -> None:
    """Excluded lockfiles do not trigger the >400-line advisory warning."""
    verify = _load_verify_module()
    rules = verify.load_risk_rules()
    changes = [
        verify.FileChange(path="uv.lock", additions=600, deletions=0),
        verify.FileChange(path="src/datapilot/core/__init__.py", additions=5, deletions=2),
    ]
    results = [verify.CheckResult(name="pytest (offline)", passed=True, elapsed_seconds=0.5)]
    card = verify.render_evidence_card(changes, results, rules)
    assert "Counted churn: `7` lines" in card
    assert "WARNING:" not in card


def test_size_warning_rendered_for_large_counted_churn() -> None:
    """Non-excluded churn over 400 lines triggers an advisory warning."""
    verify = _load_verify_module()
    rules = verify.load_risk_rules()
    changes = [
        verify.FileChange(path="src/datapilot/agent/loop.py", additions=300, deletions=150),
    ]
    results = [verify.CheckResult(name="mypy", passed=True, elapsed_seconds=0.3)]
    card = verify.render_evidence_card(changes, results, rules)
    assert "risk:red" in card
    assert "WARNING: Counted churn (450 lines)" in card
    assert "[PASS] `mypy`" in card


def test_extract_coverage_total() -> None:
    """Coverage parser extracts TOTAL percentage from pytest-cov output."""
    verify = _load_verify_module()
    sample = "Name    Stmts   Miss  Cover\nTOTAL      42      0   100%\n"
    assert verify.extract_coverage_total(sample) == "100%"
    assert verify.extract_coverage_total("no coverage here") == ""


def test_build_checks_adds_web_gates_only_when_web_changed(tmp_path: Path) -> None:
    """Conditional web lint/typecheck/test/build runs on web/ changes; --e2e & --require-pg work."""
    verify = _load_verify_module()
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text('{"name":"datapilot-web"}\n', encoding="utf-8")

    backend_only = [verify.FileChange(path="src/datapilot/api/app.py", additions=10, deletions=0)]
    backend_checks = verify.build_checks(backend_only, repo_root=tmp_path)
    backend_names = [name for name, _ in backend_checks]
    assert "web lint" not in backend_names
    assert "web typecheck" not in backend_names
    assert "web test" not in backend_names
    assert "web build" not in backend_names
    assert "web e2e" not in backend_names

    with_web = [verify.FileChange(path="web/src/App.tsx", additions=15, deletions=2)]
    web_names = [name for name, _ in verify.build_checks(with_web, repo_root=tmp_path)]
    assert "web lint" in web_names
    assert "web typecheck" in web_names
    assert "web test" in web_names
    assert "web build" in web_names
    assert "web e2e" not in web_names
    assert (
        web_names.index("web lint")
        < web_names.index("web typecheck")
        < web_names.index("web test")
        < web_names.index("web build")
    )

    e2e_checks = verify.build_checks(
        backend_only, repo_root=tmp_path, require_pg=True, include_e2e=True
    )
    e2e_map = dict(e2e_checks)
    assert "--cov-fail-under=80" in e2e_map["pytest (offline)"]
    assert "web e2e" in e2e_map
    assert "web lint" not in e2e_map


def test_parse_pytest_summary_and_smart_pg_skip_gating(monkeypatch: object) -> None:
    """Smart PG gating fails on PG-sensitive skips, warns on non-PG skips, and checks >=80% cov."""
    import subprocess
    from types import SimpleNamespace

    verify = _load_verify_module()
    rules = verify.load_risk_rules()

    sample_skip = (
        "TOTAL      14438   3878    73%\n268 passed, 48 skipped, 10 deselected in 38.26s\n"
    )
    summary = verify.parse_pytest_summary(sample_skip)
    assert summary.passed == 268
    assert summary.skipped == 48
    assert summary.deselected == 10
    assert summary.coverage_pct == 73
    assert verify.format_pytest_detail(summary) == "268 passed, 48 skipped, coverage 73%"

    def _fake_run(stdout: str, returncode: int = 0) -> object:
        return lambda *args, **kwargs: SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=""
        )

    # 1. Non-PG change with skipped PG tests passes with explicit WARNING.
    monkeypatch.setattr(subprocess, "run", _fake_run(sample_skip))  # type: ignore[attr-defined]
    docs_changes = [
        verify.FileChange(path="docs/11-dev-engineering-qa.md", additions=5, deletions=0)
    ]
    res_docs = verify.run_checks(
        checks=[("pytest (offline)", ("pytest",))],
        changes=docs_changes,
    )
    assert res_docs[0].passed is True
    assert "48 PostgreSQL test(s) skipped" in res_docs[0].warning
    card_docs = verify.render_evidence_card(docs_changes, res_docs, rules)
    assert "WARNING: 48 PostgreSQL test(s) skipped" in card_docs
    assert "268 passed, 48 skipped, coverage 73%" in card_docs

    # 2. PG-sensitive change with skipped PG tests fails loudly.
    pg_changes = [verify.FileChange(path="src/datapilot/db/tables.py", additions=2, deletions=0)]
    res_pg = verify.run_checks(
        checks=[("pytest (offline)", ("pytest",))],
        changes=pg_changes,
    )
    assert res_pg[0].passed is False
    assert "PG-sensitive files changed" in res_pg[0].warning

    # 3. 0 skipped but coverage < 80% fails post-hoc coverage floor.
    low_cov = "TOTAL      1000   210    79%\n316 passed, 10 deselected in 20.00s\n"
    monkeypatch.setattr(subprocess, "run", _fake_run(low_cov))  # type: ignore[attr-defined]
    res_low = verify.run_checks(checks=[("pytest (offline)", ("pytest",))], changes=docs_changes)
    assert res_low[0].passed is False
    assert "below the 80% threshold" in res_low[0].warning

    # 4. 0 skipped and coverage >= 80% passes cleanly without warnings.
    ok_cov = "TOTAL      1000   120    88%\n316 passed, 10 deselected in 20.00s\n"
    monkeypatch.setattr(subprocess, "run", _fake_run(ok_cov))  # type: ignore[attr-defined]
    res_ok = verify.run_checks(checks=[("pytest (offline)", ("pytest",))], changes=docs_changes)
    assert res_ok[0].passed is True
    assert res_ok[0].warning == ""
    assert res_ok[0].detail == "316 passed, coverage 88%"
