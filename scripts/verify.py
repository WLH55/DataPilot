"""One-command offline verification and Markdown evidence card generator."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

RiskTier = Literal["red", "yellow", "green"]

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = REPO_ROOT / ".github" / "risk-rules.json"
MIN_COVERAGE_PERCENT = 80
PG_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^src/datapilot/db/"),
    re.compile(r"^src/datapilot/memory/"),
    re.compile(r"^src/datapilot/api/"),
    re.compile(r"^src/datapilot/semantic/(?:.*store.*|retriever|embeddings|cli)\.py$"),
    re.compile(r"^tests/conftest\.py$"),
)
DEFAULT_CHECKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ruff check", ("uv", "run", "ruff", "check", ".")),
    ("ruff format", ("uv", "run", "ruff", "format", "--check", ".")),
    ("mypy", ("uv", "run", "mypy")),
    (
        "pytest (offline)",
        (
            "uv",
            "run",
            "pytest",
            "-m",
            "not eval and not integration",
            "--cov",
            "--cov-report=term-missing",
        ),
    ),
)
COVERAGE_RE = re.compile(r"^TOTAL\s+.*?\s+(\d+)%\s*$", re.MULTILINE)
PYTEST_COUNT_RE = re.compile(r"\b(\d+)\s+(passed|skipped|failed|error|errors|deselected)\b")
PLAYWRIGHT_MISSING_BROWSER_RE = re.compile(
    r"Executable doesn't exist|playwright install|Failed to launch chromium",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PytestSummary:
    """Parsed pytest execution counts and total coverage percentage."""

    passed: int = 0
    skipped: int = 0
    failed: int = 0
    deselected: int = 0
    coverage_pct: int | None = None


@dataclass(frozen=True)
class RiskRules:
    """Risk classification and advisory diff-size rules loaded from JSON."""

    size_warning_threshold: int
    size_exclude_patterns: tuple[re.Pattern[str], ...]
    red_patterns: tuple[re.Pattern[str], ...]
    green_patterns: tuple[re.Pattern[str], ...]


@dataclass(frozen=True)
class FileChange:
    """Normalized line churn for a single repository-relative path."""

    path: str
    additions: int
    deletions: int

    @property
    def total(self) -> int:
        return self.additions + self.deletions


@dataclass(frozen=True)
class CheckResult:
    """Execution outcome of one offline verification command."""

    name: str
    passed: bool
    elapsed_seconds: float
    detail: str = ""
    warning: str = ""


def load_risk_rules(path: Path = RULES_PATH) -> RiskRules:
    """Load shared risk-triage rules from .github/risk-rules.json."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    return RiskRules(
        size_warning_threshold=int(raw["size_warning_threshold"]),
        size_exclude_patterns=tuple(re.compile(p) for p in raw["size_exclude_patterns"]),
        red_patterns=tuple(re.compile(p) for p in raw["red_patterns"]),
        green_patterns=tuple(re.compile(p) for p in raw["green_patterns"]),
    )


def classify_path(rel_path: str, rules: RiskRules) -> RiskTier:
    """Classify a POSIX path into red > green > yellow risk precedence."""
    normalized = rel_path.replace("\\", "/")
    if any(pattern.search(normalized) for pattern in rules.red_patterns):
        return "red"
    if any(pattern.search(normalized) for pattern in rules.green_patterns):
        return "green"
    return "yellow"


def is_size_excluded(rel_path: str, rules: RiskRules) -> bool:
    """Return True when a path is excluded from the advisory diff-size count."""
    normalized = rel_path.replace("\\", "/")
    return any(pattern.search(normalized) for pattern in rules.size_exclude_patterns)


def _parse_numstat(output: str) -> list[FileChange]:
    changes: list[FileChange] = []
    for line in output.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_raw, del_raw, path = parts
        additions = 0 if add_raw == "-" else int(add_raw)
        deletions = 0 if del_raw == "-" else int(del_raw)
        changes.append(
            FileChange(path=path.replace("\\", "/"), additions=additions, deletions=deletions)
        )
    return changes


def _count_file_lines(path: Path) -> int:
    try:
        return sum(1 for _ in path.open("rb"))
    except OSError:
        return 0


def collect_changes(repo_root: Path = REPO_ROOT, base_ref: str | None = None) -> list[FileChange]:
    """Collect changed files against base_ref or from the local working tree."""
    if base_ref:
        proc = subprocess.run(
            ["git", "diff", "--numstat", f"{base_ref}...HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return _parse_numstat(proc.stdout)

    tracked = subprocess.run(
        ["git", "diff", "--numstat", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    by_path: dict[str, FileChange] = {item.path: item for item in _parse_numstat(tracked.stdout)}
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    for rel in untracked.stdout.splitlines():
        norm = rel.replace("\\", "/").strip()
        if norm and norm not in by_path:
            by_path[norm] = FileChange(
                path=norm,
                additions=_count_file_lines(repo_root / norm),
                deletions=0,
            )
    return sorted(by_path.values(), key=lambda item: item.path)


def extract_coverage_total(output: str) -> str:
    """Extract the TOTAL coverage percentage from pytest-cov terminal output."""
    match = COVERAGE_RE.search(output)
    return f"{match.group(1)}%" if match else ""


def parse_pytest_summary(output: str) -> PytestSummary:
    """Parse passed/skipped/failed/deselected counts and total coverage from pytest output."""
    cov_match = COVERAGE_RE.search(output)
    coverage_pct = int(cov_match.group(1)) if cov_match else None

    counts = {"passed": 0, "skipped": 0, "failed": 0, "deselected": 0}
    summary_line = ""
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if " in " in stripped and PYTEST_COUNT_RE.search(stripped):
            summary_line = stripped
            break
    for num_raw, label in PYTEST_COUNT_RE.findall(summary_line):
        num = int(num_raw)
        if label in ("error", "errors"):
            counts["failed"] += num
        elif label in counts:
            counts[label] += num

    return PytestSummary(
        passed=counts["passed"],
        skipped=counts["skipped"],
        failed=counts["failed"],
        deselected=counts["deselected"],
        coverage_pct=coverage_pct,
    )


def format_pytest_detail(summary: PytestSummary) -> str:
    """Format compact pytest outcome detail for the evidence card."""
    parts: list[str] = []
    if summary.passed or summary.skipped or summary.failed:
        parts.append(f"{summary.passed} passed")
        if summary.skipped:
            parts.append(f"{summary.skipped} skipped")
        if summary.failed:
            parts.append(f"{summary.failed} failed")
    if summary.coverage_pct is not None:
        parts.append(f"coverage {summary.coverage_pct}%")
    return ", ".join(parts)


def has_pg_sensitive_changes(changes: Sequence[FileChange]) -> bool:
    """Return True when any changed path touches PostgreSQL-backed code or fixtures."""
    for item in changes:
        normalized = item.path.replace("\\", "/")
        if any(pattern.search(normalized) for pattern in PG_SENSITIVE_PATTERNS):
            return True
    return False


def build_checks(
    changes: Sequence[FileChange],
    repo_root: Path = REPO_ROOT,
    *,
    require_pg: bool = False,
    include_e2e: bool = False,
) -> list[tuple[str, tuple[str, ...]]]:
    """Return offline Python checks plus conditional web checks and optional E2E smoke."""
    checks: list[tuple[str, tuple[str, ...]]] = []
    for name, cmd in DEFAULT_CHECKS:
        if name == "pytest (offline)" and require_pg:
            checks.append((name, (*cmd, f"--cov-fail-under={MIN_COVERAGE_PERCENT}")))
        else:
            checks.append((name, cmd))

    has_web_changes = any(item.path.startswith("web/") for item in changes)
    has_web_pkg = (repo_root / "web" / "package.json").is_file()
    if has_web_pkg and (has_web_changes or include_e2e):
        pnpm_bin = shutil.which("pnpm") or "pnpm"
        if has_web_changes:
            checks.append(("web lint", (pnpm_bin, "--dir", "web", "lint")))
            checks.append(("web typecheck", (pnpm_bin, "--dir", "web", "typecheck")))
            checks.append(("web test", (pnpm_bin, "--dir", "web", "test")))
            checks.append(("web build", (pnpm_bin, "--dir", "web", "build")))
        if include_e2e:
            checks.append(("web e2e", (pnpm_bin, "--dir", "web", "test:e2e")))
    return checks


def run_checks(
    repo_root: Path = REPO_ROOT,
    checks: Sequence[tuple[str, tuple[str, ...]]] | None = None,
    *,
    changes: Sequence[FileChange] = (),
    require_pg: bool = False,
) -> list[CheckResult]:
    """Run all offline quality checks and capture pass/fail status, warnings, and timings."""
    selected_checks = DEFAULT_CHECKS if checks is None else checks
    pg_sensitive = has_pg_sensitive_changes(changes)
    results: list[CheckResult] = []
    child_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    for name, cmd in selected_checks:
        start = time.monotonic()
        proc = subprocess.run(
            cmd,
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            check=False,
        )
        elapsed = time.monotonic() - start
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        passed = proc.returncode == 0
        detail = ""
        warning = ""

        if name == "pytest (offline)":
            summary = parse_pytest_summary(combined)
            detail = format_pytest_detail(summary)
            if summary.skipped > 0:
                if require_pg or pg_sensitive:
                    passed = False
                    reason = "--require-pg" if require_pg else "PG-sensitive files changed"
                    warning = (
                        f"{summary.skipped} PostgreSQL test(s) skipped while {reason}; "
                        "set DATAPILOT_TEST_DATABASE_URL (e.g. in .env.test) and start "
                        "PostgreSQL before committing."
                    )
                else:
                    warning = (
                        f"{summary.skipped} PostgreSQL test(s) skipped locally "
                        "(configure DATAPILOT_TEST_DATABASE_URL in .env.test to run full suite)."
                    )
            elif (
                passed
                and summary.coverage_pct is not None
                and summary.coverage_pct < MIN_COVERAGE_PERCENT
            ):
                passed = False
                warning = (
                    f"Offline pytest coverage {summary.coverage_pct}% is below "
                    f"the {MIN_COVERAGE_PERCENT}% threshold."
                )

        if not passed:
            tail = "\n".join(combined.splitlines()[-25:])
            print(f"\n--- FAILED: {name} ---\n{tail}", flush=True)
            if warning:
                print(f"Reason: {warning}", flush=True)
            if name == "web e2e" and PLAYWRIGHT_MISSING_BROWSER_RE.search(combined):
                print(
                    "Hint: install Playwright Chromium once via: "
                    "pnpm --dir web exec playwright install chromium",
                    flush=True,
                )
            print("", flush=True)

        results.append(
            CheckResult(
                name=name,
                passed=passed,
                elapsed_seconds=elapsed,
                detail=detail,
                warning=warning,
            )
        )
    return results


def render_evidence_card(
    changes: list[FileChange],
    results: list[CheckResult],
    rules: RiskRules,
) -> str:
    """Render a compact Markdown evidence card for human review."""
    grouped: dict[RiskTier, list[FileChange]] = {"red": [], "yellow": [], "green": []}
    counted_lines = 0
    for item in changes:
        grouped[classify_path(item.path, rules)].append(item)
        if not is_size_excluded(item.path, rules):
            counted_lines += item.total

    overall_tier: RiskTier = "red" if grouped["red"] else "yellow" if grouped["yellow"] else "green"
    lines = [
        "### DataPilot Verification Evidence",
        f"- Risk tier: `risk:{overall_tier}` | Files: `{len(changes)}` | "
        f"Counted churn: `{counted_lines}` lines (threshold `{rules.size_warning_threshold}`)",
    ]
    if counted_lines > rules.size_warning_threshold:
        lines.append(
            f"- WARNING: Counted churn ({counted_lines} lines) exceeds "
            f"{rules.size_warning_threshold}; consider splitting this PR."
        )
    for res in results:
        if res.warning:
            lines.append(f"- WARNING: {res.warning}")
    if results:
        lines.append("- Checks:")
        for res in results:
            status = "PASS" if res.passed else "FAIL"
            extra = f" ({res.detail})" if res.detail else ""
            lines.append(f"  - [{status}] `{res.name}` {res.elapsed_seconds:.2f}s{extra}")
    for tier, label in (("red", "Red"), ("yellow", "Yellow"), ("green", "Green")):
        items = grouped[tier]
        if items:
            summary = ", ".join(f"`{i.path}` (+{i.additions}/-{i.deletions})" for i in items)
            lines.append(f"- {label} ({len(items)}): {summary}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for offline verification."""
    parser = argparse.ArgumentParser(description="Run DataPilot offline verification checks.")
    parser.add_argument("--base", default=None, help="Git base ref for PR diff comparison.")
    parser.add_argument(
        "--skip-checks",
        action="store_true",
        help="Only output risk triage summary without running quality checks.",
    )
    parser.add_argument(
        "--require-pg",
        action="store_true",
        help="Fail verification if PostgreSQL storage tests are skipped or coverage < 80%%.",
    )
    parser.add_argument(
        "--e2e",
        action="store_true",
        help="Run Playwright headless Chromium E2E smoke tests in web/.",
    )
    args = parser.parse_args(argv)
    rules = load_risk_rules()
    changes = collect_changes(base_ref=args.base)
    results = (
        []
        if args.skip_checks
        else run_checks(
            checks=build_checks(changes, require_pg=args.require_pg, include_e2e=args.e2e),
            changes=changes,
            require_pg=args.require_pg,
        )
    )
    print(render_evidence_card(changes, results, rules))
    return 0 if all(item.passed for item in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
