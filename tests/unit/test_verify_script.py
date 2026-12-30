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
    """Conditional web typecheck/test/build runs only when web/ changes and package.json exists."""
    verify = _load_verify_module()
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text('{"name":"datapilot-web"}\n', encoding="utf-8")

    backend_only = [verify.FileChange(path="src/datapilot/api/app.py", additions=10, deletions=0)]
    backend_names = [name for name, _ in verify.build_checks(backend_only, repo_root=tmp_path)]
    assert "web typecheck" not in backend_names
    assert "web test" not in backend_names
    assert "web build" not in backend_names

    with_web = [verify.FileChange(path="web/src/App.tsx", additions=15, deletions=2)]
    web_names = [name for name, _ in verify.build_checks(with_web, repo_root=tmp_path)]
    assert "web typecheck" in web_names
    assert "web test" in web_names
    assert "web build" in web_names
    assert (
        web_names.index("web typecheck")
        < web_names.index("web test")
        < web_names.index("web build")
    )
