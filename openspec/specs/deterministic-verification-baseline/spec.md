# deterministic-verification-baseline Specification

## Purpose

Provide an offline, deterministic verification baseline for DataPilot so agent-authored changes are checked by automated code and summarized with a concise risk-tiered evidence card before human review.

## Requirements

### Requirement: Shared PR and local risk classification
The repository SHALL define file risk tiers (`red`, `yellow`, `green`), an advisory diff line threshold (`400`), and size-exclusion patterns in `.github/risk-rules.json` as a single source of truth shared by local verification and GitHub PR triage.

#### Scenario: Red precedence over green
- **WHEN** a changed file matches both a `red_patterns` rule and a `green_patterns` rule
- **THEN** the file MUST be classified as `red`

#### Scenario: Lockfiles excluded from size warning
- **WHEN** a change modifies `uv.lock` with 500 lines and 10 lines in `src/datapilot/core/__init__.py`
- **THEN** the size warning threshold MUST evaluate only the 10 non-excluded lines and MUST NOT emit a >400-line warning

### Requirement: One-command local evidence verifier
The repository SHALL provide `scripts/verify.py` to classify changed files, run the offline Python quality checks (`ruff check`, `ruff format --check`, `mypy`, `pytest` excluding `eval` and `integration` with coverage output), conditionally run frontend checks (`pnpm typecheck` and `pnpm build` in `web/`) whenever `web/` files are present in the change set and `web/package.json` exists, and print a compact Markdown evidence card.

#### Scenario: Advisory size warning does not block passing checks
- **WHEN** non-excluded changed lines exceed 400 and all quality checks pass
- **THEN** `scripts/verify.py` MUST print a split warning in the evidence card and exit with code `0`

#### Scenario: Failing check blocks verification
- **WHEN** any Python or triggered frontend quality check returns a non-zero exit code
- **THEN** `scripts/verify.py` MUST mark that check failed in the evidence card and exit non-zero

#### Scenario: Frontend changes automatically trigger web typecheck and build
- **WHEN** a local change modifies files under `web/` and `scripts/verify.py` runs
- **THEN** `scripts/verify.py` MUST execute `pnpm typecheck` and `pnpm build` in `web/` and report their pass/fail status in the evidence card

#### Scenario: Backend-only changes skip frontend build overhead
- **WHEN** a local change touches no files under `web/` and `scripts/verify.py` runs
- **THEN** `scripts/verify.py` MUST run only the Python offline checks and omit frontend build steps

### Requirement: Offline CI covers dev and master branches
`.github/workflows/ci.yml` SHALL trigger `pull_request` and `push` quality checks on both `master` and `dev`.

#### Scenario: Pull request targeting dev triggers CI
- **WHEN** a pull request is opened or updated against `dev`
- **THEN** the CI workflow MUST run `quality`, `web-quality`, `secret-scan`, `workflow-lint`, and `docker-check`

### Requirement: Automated architecture and safety boundary checks
`tests/unit/test_architecture_boundaries.py` SHALL enforce Python dependency boundaries, `data/guardrails/` engine neutrality, `skills/` non-executable safety, and `web/src/` XSS pattern bans in offline pytest.

#### Scenario: Forbidden import or engine branch fails pytest
- **WHEN** `core/` imports a non-whitelisted package, `agent/` imports a warehouse driver or FastAPI, any module imports `asyncpg`/`langchain`/`sqlalchemy.orm`, or `data/guardrails/` branches on `doris` or `mysql`
- **THEN** `test_datapilot_architecture_import_boundaries` MUST fail with the offending file and reason

#### Scenario: Executable skill or unsafe web pattern fails pytest
- **WHEN** a file in `skills/` uses a forbidden script extension or contains `formatter: function`, or a file in `web/src/` contains `eval(`, `new Function`, or `dangerouslySetInnerHTML`
- **THEN** the corresponding boundary test MUST fail with the offending file and reason

### Requirement: Empirical-first and risk-gated review policy
`AGENTS.md` SHALL require empirical checks to pass before any subagent review, limit subagent reviews to `risk:red` changes focusing on business semantics, and require fixed bugs to be encoded as deterministic checks or tests before adding prose rules.

#### Scenario: Green or yellow change skips mandatory subagent review
- **WHEN** a change only touches `green` or `yellow` files and `scripts/verify.py` / CI are green
- **THEN** the change MAY proceed directly to human review using the evidence card without launching a subagent reviewer
