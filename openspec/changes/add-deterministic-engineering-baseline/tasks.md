# Tasks

- [x] 1.1 Create `.github/risk-rules.json` with `size_warning_threshold`, `size_exclude_patterns`, `red_patterns`, and `green_patterns`
- [x] 1.2 Update `.github/workflows/ci.yml` to trigger on both `master` and `dev`
- [x] 1.3 Add `.github/workflows/pr-risk-triage.yml` reading `.github/risk-rules.json` to label PRs and update sticky review summary
- [x] 2.1 Implement `scripts/verify.py` for diff risk classification, advisory size warning, offline checks, and Markdown evidence card output
- [x] 2.2 Implement `tests/unit/test_architecture_boundaries.py` with Python import/engine checks, `skills/` safety scan, `web/src/` safety scan, and self-tests
- [x] 2.3 Implement `tests/unit/test_verify_script.py` covering risk classification precedence, size exclusion/warning, and evidence formatting
- [x] 3.1 Update `AGENTS.md` with `scripts/verify.py`, empirical-first / `risk:red`-only subagent review policy, and bug-to-gate rule
- [x] 4.1 Run `uv run python scripts/verify.py` and confirm all checks pass cleanly
- [x] 4.2 Commit changes to `dev` and force-push `dev` to `origin` with `--force-with-lease`
