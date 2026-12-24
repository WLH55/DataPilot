# Proposal: Add Deterministic Engineering Baseline

## Why

DataPilot is restarting formal implementation on `dev` from the minimal skeleton commit (`4d706d8`). Relying on prose rules in `AGENTS.md` or running adversarial AI reviews on every diff is expensive and noisy. Following the principle of pushing agent judgment into deterministic code, we should establish an offline, low-friction verification baseline before writing feature modules.

Right now:
- `.github/workflows/ci.yml` only triggers on `master`, leaving `dev` unprotected.
- There is no single-command local verifier producing a concise evidence summary (risk tier, line count, check pass/fail, coverage).
- Architectural and safety boundaries (module imports, engine decoupling in `data/guardrails/`, executable script bans in `skills/`, XSS pattern bans in `web/src/`) are not yet enforced by automated offline tests.
- `AGENTS.md` does not yet codify empirical-first verification, risk-gated subagent review, or the bug-to-gate rule.

## What Changes

- **Single source of truth for PR/diff risk classification**: Add `.github/risk-rules.json` defining `red` / `yellow` / `green` regex patterns, `size_warning_threshold: 400`, and `size_exclude_patterns` (e.g., `uv.lock`, `web/pnpm-lock.yaml`).
- **PR risk triage workflow**: Add `.github/workflows/pr-risk-triage.yml` that reads `.github/risk-rules.json`, labels PRs (`risk:red` / `risk:yellow` / `risk:green`), and posts/updates a sticky review guidance comment.
- **CI branch coverage**: Update `.github/workflows/ci.yml` so `pull_request` and `push` trigger on both `master` and `dev`.
- **One-command local verifier**: Add `scripts/verify.py` that inspects `git diff` (staged/unstaged/untracked or `--base <ref>`), classifies files via `.github/risk-rules.json`, warns when non-excluded total churn exceeds 400 lines, runs offline checks (`ruff check`, `ruff format --check`, `mypy`, `pytest -m "not eval and not integration" --cov --cov-report=term-missing`), and prints a compact markdown evidence summary.
- **Deterministic architecture & safety boundary tests**: Add `tests/unit/test_architecture_boundaries.py` enforcing:
  - Python import boundaries (`core/` zero external framework whitelist, `agent/` forbidden imports, global bans on `asyncpg`/`langchain`/`sqlalchemy.orm`, `data/guardrails/` engine-agnostic imports and no `doris`/`mysql` branch comparisons).
  - `skills/` safety scan (forbids `.py`/`.sh`/`.js`/`.ts` scripts and `formatter: function` patterns).
  - `web/src/` safety scan (forbids `eval(`, `new Function`, and unannotated `dangerouslySetInnerHTML`).
- **Verifier unit tests**: Add `tests/unit/test_verify_script.py` testing risk classification, size exclusion/warning logic, and evidence formatting.
- **Tightened `AGENTS.md` policy**: Update `AGENTS.md` to reference `scripts/verify.py`, enforce empirical-first verification before any subagent review, restrict subagent reviews to `risk:red` changes focusing on business semantics, and codify the bug-to-gate rule.

## Out of Scope

- Adding a `web/` CI job (deferred until `web/` is initialized).
- Adding `hypothesis` property-based testing dependencies (deferred until `data/guardrails/` is implemented).
- Migrating `tianji_bi` test warehouse fixtures or `evals/` datasets from `feat/mvp-dev`.
- Hard-failing pytest on `--cov-fail-under` (deferred until the first `core/` module lands).
- Introducing a heavy `.opencodereview/rule.json` configuration.
