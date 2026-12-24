# Design: Deterministic Engineering Baseline

## Context

`dev` sits at skeleton commit `4d706d8` with empty `__init__.py` packages under `src/datapilot/` and `.gitkeep` placeholders for `web/`, `skills/`, and `evals/`. Tooling in `pyproject.toml` already includes `ruff`, `mypy` (`disallow_untyped_defs = true`), `pytest`, and `pytest-cov`.

## Key Decisions

1. **Shared Risk Rules (`.github/risk-rules.json`)**
   - Stores `size_warning_threshold` (`400`), `size_exclude_patterns` (lockfiles such as `uv.lock` and `web/pnpm-lock.yaml`), `red_patterns`, and `green_patterns` (anything matching neither defaults to `yellow`).
   - Precedence: `red` > `green` > `yellow` (so a file matching both `red` and `green` is treated as `red`).
   - Consumed directly by both `scripts/verify.py` (Python stdlib `json` + `re`) and `.github/workflows/pr-risk-triage.yml` (Node `fs` + `RegExp`).

2. **Local Verifier (`scripts/verify.py`)**
   - Uses only Python stdlib so it runs with `uv run python scripts/verify.py` without extra dependencies.
   - Diff discovery:
     - With `--base <ref>`: runs `git diff --numstat <ref>...HEAD` (matches PR comparison).
     - Without `--base`: aggregates staged + unstaged `git diff --numstat HEAD` and counts lines of untracked non-ignored files from `git ls-files --others --exclude-standard`.
   - Size warning is strictly advisory (never fails exit code) and excludes files matching `size_exclude_patterns`.
   - Runs the 4 offline CI checks sequentially (`ruff check .`, `ruff format --check .`, `mypy`, `pytest -m "not eval and not integration" --cov --cov-report=term-missing`), records pass/fail and elapsed seconds, and extracts the `TOTAL` coverage percentage from pytest output.
   - Exits non-zero if any check fails; outputs a compact Markdown evidence card suitable for pasting into a PR or review handoff.

3. **Architecture & Safety Boundary Tests (`tests/unit/test_architecture_boundaries.py`)**
   - Python AST checks operate on `src/datapilot/` and include self-tests against temporary fixture trees so violations are proven caught.
   - `skills/` check scans existing files under `skills/` (excluding `.gitkeep`) for forbidden executable extensions (`.py`, `.sh`, `.bash`, `.js`, `.mjs`, `.ts`, `.ps1`) and JS `formatter\s*:\s*function` strings.
   - `web/src/` check scans existing `.ts`/`.tsx`/`.js`/`.jsx` files under `web/src/` for `eval(`, `new Function`, and `dangerouslySetInnerHTML`.
   - Both directory scans pass cleanly while those directories contain only `.gitkeep`, and immediately enforce invariants once files are added.

4. **CI Workflow Coverage (`.github/workflows/ci.yml`)**
   - Add `dev` alongside `master` under `on.pull_request.branches` and `on.push.branches`.
   - Keep `secret-scan`, `workflow-lint`, and `docker-check` intact.

5. **PR Risk Triage Workflow (`.github/workflows/pr-risk-triage.yml`)**
   - Reads `.github/risk-rules.json` after checking out the repository (`actions/checkout` pinned to the same SHA as `ci.yml`).
   - Maintains minimal permissions (`contents: read`, `issues: write`, `pull-requests: write`) and gracefully degrades with warnings on fork PRs where label/comment writes are forbidden.

6. **`AGENTS.md` Tightening**
   - Updates section 6 to recommend `uv run python scripts/verify.py` as the primary entry point.
   - Adds empirical-first + `risk:red`-only subagent review policy (semantics and business boundaries only, no style/format nitpicking).
   - Adds the bug-to-gate rule: every fixed bug is converted into an AST check, regression test, or property test first; prose rules in `AGENTS.md` are the last resort.
