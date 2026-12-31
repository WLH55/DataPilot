# deterministic-verification-baseline Specification

## Purpose

Provide an offline, deterministic verification baseline for DataPilot so agent-authored changes are checked by automated code and summarized with a concise risk-tiered evidence card before human review.

## Requirements

### Requirement: Shared PR and local risk classification
The repository SHALL define file risk tiers (`red`, `yellow`, `green`), an advisory diff line threshold (`400`), and size-exclusion patterns in `.github/risk-rules.json` as a single source of truth shared by local verification and GitHub PR triage. `red_patterns` SHALL cover security-critical data execution, authentication/session isolation, and verification guardrail files—specifically `src/datapilot/data/duckdb_executor.py`, `src/datapilot/data/executor.py`, `src/datapilot/data/parquet_store.py`, `src/datapilot/api/deps.py`, `src/datapilot/api/settings.py`, `src/datapilot/memory/session_store.py`, `tests/unit/test_architecture_boundaries.py`, `tests/conftest.py`, and `scripts/verify.py`—in addition to existing guardrails, adapters, core security, agent, db, workflow, Dockerfile, and `pyproject.toml` patterns (without obsolete `data/.*sandbox` patterns), while keeping ordinary business routes (`src/datapilot/api/routes/*`) in `yellow`.

#### Scenario: Red precedence over green
- **WHEN** a changed file matches both a `red_patterns` rule and a `green_patterns` rule (such as `tests/unit/test_architecture_boundaries.py` or `tests/conftest.py`, which also match `^tests/` in `green_patterns`)
- **THEN** the file MUST be classified as `red`

#### Scenario: Data execution, auth, and session isolation files classify as red
- **WHEN** a change modifies `src/datapilot/data/duckdb_executor.py`, `src/datapilot/data/executor.py`, `src/datapilot/data/parquet_store.py`, `src/datapilot/api/deps.py`, `src/datapilot/api/settings.py`, `src/datapilot/memory/session_store.py`, or `scripts/verify.py`
- **THEN** the file MUST be classified as `red`

#### Scenario: Ordinary business API routes remain yellow
- **WHEN** a change modifies `src/datapilot/api/routes/assets.py` without touching any red-zone path
- **THEN** the file MUST be classified as `yellow`

#### Scenario: Lockfiles excluded from size warning
- **WHEN** a change modifies `uv.lock` with 500 lines and 10 lines in `src/datapilot/core/__init__.py`
- **THEN** the size warning threshold MUST evaluate only the 10 non-excluded lines and MUST NOT emit a >400-line warning

### Requirement: One-command local evidence verifier
The repository SHALL provide `scripts/verify.py` to classify changed files, run the offline Python quality checks (`ruff check`, `ruff format --check`, `mypy`, `pytest` excluding `eval` and `integration` with coverage output), conditionally run fast frontend checks (`pnpm lint`, `pnpm typecheck`, `pnpm test`, and `pnpm build` in `web/`) whenever `web/` files are present in the change set and `web/package.json` exists, optionally run headless browser E2E smoke tests (`pnpm test:e2e` in `web/`) when `--e2e` is passed, and print a compact Markdown evidence card. The evidence card MUST display pytest `passed` and `skipped` counts alongside total coverage and MUST emit a visible `WARNING` whenever `skipped > 0`. When `skipped > 0` and either `--require-pg` is passed or any changed file matches PostgreSQL-dependent paths (`src/datapilot/db/`, `src/datapilot/memory/`, `src/datapilot/api/`, `src/datapilot/semantic/*store*.py`, `src/datapilot/semantic/retriever.py`, `src/datapilot/semantic/embeddings.py`, `src/datapilot/semantic/cli.py`, or `tests/conftest.py`), `scripts/verify.py` MUST fail `pytest (offline)` with actionable remediation guidance and exit non-zero. When `--require-pg` is passed or pytest completes with `skipped == 0`, `scripts/verify.py` MUST also enforce an 80% minimum coverage floor (`--cov-fail-under=80`).

#### Scenario: Advisory size warning does not block passing checks
- **WHEN** non-excluded changed lines exceed 400 and all quality checks pass
- **THEN** `scripts/verify.py` MUST print a split warning in the evidence card and exit with code `0`

#### Scenario: Failing check blocks verification
- **WHEN** any Python or triggered frontend quality check returns a non-zero exit code
- **THEN** `scripts/verify.py` MUST mark that check failed in the evidence card and exit non-zero

#### Scenario: PG-sensitive changes fail verification when PG tests are skipped locally
- **WHEN** a local change modifies a file under `src/datapilot/db/`, `src/datapilot/memory/`, `src/datapilot/api/`, or a PostgreSQL store module and pytest reports `skipped > 0`
- **THEN** `scripts/verify.py` MUST display the `passed`/`skipped` counts, emit a `WARNING` with `DATAPILOT_TEST_DATABASE_URL` / `.env.test` guidance, mark `pytest (offline)` as failed, and exit non-zero

#### Scenario: Non-PG changes warn without blocking when PG tests are skipped locally
- **WHEN** a local change only modifies non-PG files (such as `docs/` or `web/`) without `--require-pg` and pytest passes all executed tests while skipping PG tests
- **THEN** `scripts/verify.py` MUST display the `passed`/`skipped` counts and a visible `WARNING` in the evidence card and exit with code `0`

#### Scenario: Explicit --require-pg flag enforces PG execution and 80% coverage floor
- **WHEN** a developer runs `scripts/verify.py --require-pg`
- **THEN** `scripts/verify.py` MUST fail if any test is skipped or if total coverage falls below 80%

#### Scenario: Frontend changes automatically trigger web typecheck and build
- **WHEN** a local change modifies files under `web/` and `scripts/verify.py` runs without `--e2e`
- **THEN** `scripts/verify.py` MUST execute `pnpm lint`, `pnpm typecheck`, `pnpm test`, and `pnpm build` in `web/` and report their pass/fail status in the evidence card without launching Playwright E2E

#### Scenario: On-demand --e2e flag executes Playwright smoke tests locally
- **WHEN** a developer runs `scripts/verify.py --e2e`
- **THEN** `scripts/verify.py` MUST execute `pnpm test:e2e` in `web/` and surface a `pnpm --dir web exec playwright install chromium` hint if the Chromium binary is missing

#### Scenario: Backend-only changes skip frontend build overhead
- **WHEN** a local change touches no files under `web/` and `scripts/verify.py` runs without `--e2e`
- **THEN** `scripts/verify.py` MUST run only the Python offline checks and omit frontend steps

### Requirement: Offline CI covers dev and master branches
`.github/workflows/ci.yml` SHALL trigger `pull_request` and `push` quality checks on both `master` and `dev`.

#### Scenario: Pull request targeting dev triggers CI
- **WHEN** a pull request is opened or updated against `dev`
- **THEN** the CI workflow MUST run `quality`, `web-quality`, `web-e2e`, `secret-scan`, `workflow-lint`, and `docker-check`

### Requirement: Automated architecture and safety boundary checks
`tests/unit/test_architecture_boundaries.py` SHALL enforce Python dependency boundaries, `data/guardrails/` engine neutrality, `skills/` non-executable safety, `web/src/` XSS pattern bans, and repository-wide high-confidence static secret scanning (across `src/`, `tests/`, `web/src/`, `deploy/`, `evals/`, `scripts/`, and `.github/`, excluding documented placeholder files and explicitly scoped synthetic test fixtures) in offline pytest.

#### Scenario: Forbidden import or engine branch fails pytest
- **WHEN** `core/` imports a non-whitelisted package, `agent/` imports a warehouse driver or FastAPI, any module imports `asyncpg`/`langchain`/`sqlalchemy.orm`, or `data/guardrails/` branches on `doris` or `mysql`
- **THEN** `test_datapilot_architecture_import_boundaries` MUST fail with the offending file and reason

#### Scenario: Executable skill or unsafe web pattern fails pytest
- **WHEN** a file in `skills/` uses a forbidden script extension or contains `formatter: function`, or a file in `web/src/` contains `eval(`, `new Function`, or `dangerouslySetInnerHTML`
- **THEN** the corresponding boundary test MUST fail with the offending file and reason

#### Scenario: Hardcoded credential or API key fails local offline pytest
- **WHEN** a tracked source, web, deploy, script, workflow, or test file introduces a high-confidence API key or hardcoded database password pattern outside allowed placeholder/synthetic-fixture markers
- **THEN** the secret boundary test in `tests/unit/test_architecture_boundaries.py` MUST fail locally before commit and report the offending file and pattern label

### Requirement: Cross-stack REST and SSE contract alignment
Offline unit tests (`tests/unit/test_api_contracts.py`) SHALL verify field-name alignment between core backend REST schemas (`src/datapilot/api/schemas.py`), nested contract models (`src/datapilot/core/contracts.py`), and frontend TypeScript interfaces (`web/src/lib/types.ts`), as well as exact alignment between backend SSE event kinds (`AgentEventKind`) and frontend SSE event kinds (`AgentStreamEventKind`).

#### Scenario: Backend schema rename fails offline pytest immediately
- **WHEN** a field is renamed, added, or removed on a covered backend Pydantic schema or core contract model without updating `web/src/lib/types.ts`
- **THEN** `tests/unit/test_api_contracts.py` MUST fail during offline pytest with the mismatched type and field names

#### Scenario: SSE event enum drift fails offline pytest immediately
- **WHEN** a new or renamed event kind is present in backend `AgentEventKind` without a matching entry in frontend `AgentStreamEventKind` (or vice versa)
- **THEN** `tests/unit/test_api_contracts.py` MUST fail during offline pytest reporting the event kind mismatch

### Requirement: Empirical-first and risk-gated review policy
`AGENTS.md` SHALL require empirical checks to pass before any subagent review, limit subagent reviews to `risk:red` changes focusing on business semantics, and require fixed bugs to be encoded as deterministic checks or tests before adding prose rules.

#### Scenario: Green or yellow change skips mandatory subagent review
- **WHEN** a change only touches `green` or `yellow` files and `scripts/verify.py` / CI are green
- **THEN** the change MAY proceed directly to human review using the evidence card without launching a subagent reviewer
