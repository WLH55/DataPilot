# ci-quality-pipeline Specification

## Purpose

Defines the continuous integration pipeline that enforces code style, formatting, naming, static type safety, offline test execution, secret scanning, workflow validation, and non-pushing container build checks on pull requests and `dev` / `master`.

## Requirements

### Requirement: Trunk-based CI triggers and concurrency control
The CI workflow SHALL trigger on pull requests targeting `master` or `dev`, pushes to `master` or `dev`, and manual dispatch, and SHALL cancel superseded in-progress runs for the same pull request while preserving branch push runs.

#### Scenario: New pull request commit cancels stale CI run
- **WHEN** a new commit is pushed to an open pull request targeting `master` or `dev` while an earlier CI run for that pull request is still executing
- **THEN** the superseded pull request CI run is canceled and the latest commit's CI run executes

#### Scenario: Concurrent pushes to protected branches are not canceled
- **WHEN** two commits are pushed to `master` or `dev` in quick succession
- **THEN** the branch CI runs are preserved rather than canceled mid-flight

### Requirement: Python 3.12 static quality and offline test gates
The CI workflow SHALL execute on Python 3.12 using locked dependencies and SHALL enforce linting, formatting verification, static type checking, and offline test execution (excluding `eval` and `integration` tests) with a test coverage summary and an enforced minimum coverage floor of 80% (`--cov-fail-under=80`).

#### Scenario: Lint, format, or type violation fails CI
- **WHEN** a pull request introduces an unformatted file, lint violation, or static type error inside checked paths
- **THEN** the CI job exits non-zero and reports the failing check before merge

#### Scenario: Coverage drop below 80% fails CI
- **WHEN** a pull request reduces total offline Python test coverage in the CI `quality` job below 80%
- **THEN** pytest exits non-zero due to `--cov-fail-under=80` and blocks merge

#### Scenario: Baseline offline CI run succeeds and outputs coverage summary
- **WHEN** a commit with valid formatting, types, passing offline tests, and at least 80% coverage runs CI
- **THEN** the workflow completes with zero errors and emits a coverage summary for the executed tests

### Requirement: Secret leak scanning and workflow static validation
The CI workflow SHALL scan repository changes for exposed credentials or API keys and SHALL statically validate GitHub Actions workflow files for syntax, expression, and runner errors.

#### Scenario: Hardcoded secret triggers CI failure
- **WHEN** a commit introduces a recognized API key or credential secret pattern
- **THEN** the secret scanning job fails and blocks the CI check

#### Scenario: Malformed workflow YAML fails validation
- **WHEN** a pull request introduces invalid GitHub Actions syntax or an invalid context expression in `.github/workflows/`
- **THEN** workflow linting fails and surfaces the diagnostic error

### Requirement: Non-pushing container build verification
The CI workflow SHALL build the `linux/amd64` container image on CI runs to verify buildability without authenticating to or pushing images to any remote registry.

#### Scenario: Broken Dockerfile blocks CI without registry side effects
- **WHEN** a pull request breaks the container build instructions
- **THEN** the container build verification job fails on CI and performs no image push to GHCR

### Requirement: Ephemeral PostgreSQL for storage tests
The CI `quality` job SHALL start a throwaway PostgreSQL 17 service container for the offline test run and expose its connection to tests. Storage tests MUST execute against it in CI and MUST NOT be silently skipped there; in local runs, `tests/conftest.py` SHALL resolve `DATAPILOT_TEST_DATABASE_URL` via the unified test-environment loader (`.env` -> `.env.test` -> `.env.test.local` -> process environment, skipping `.env.local`) and skip storage tests only when the variable remains unset. Before executing Alembic migrations or truncating tables, `tests/conftest.py` SHALL fail closed if the target database name does not contain `test` (case-insensitive). Per-test cleanup SHALL dynamically truncate all tables declared in SQLAlchemy `metadata.sorted_tables`, and PG-backed tests SHALL verify a full Alembic `upgrade head` -> `downgrade base` -> `upgrade head` migration roundtrip across all revisions.

#### Scenario: Storage tests run against the CI database
- **WHEN** CI runs the offline pytest suite
- **THEN** tests that require PostgreSQL connect to the service container and execute rather than being reported as skipped

#### Scenario: Missing test database fails CI instead of skipping
- **WHEN** the test database connection setting is absent while running inside GitHub Actions
- **THEN** PostgreSQL-dependent tests fail with an explicit configuration error

#### Scenario: Non-test database URL is rejected fail-closed
- **WHEN** `DATAPILOT_TEST_DATABASE_URL` points to a database whose name does not contain `test` (such as `datapilot`)
- **THEN** `tests/conftest.py` MUST fail immediately before running Alembic migrations or `TRUNCATE`

#### Scenario: Local run without database skips storage tests
- **WHEN** a developer runs the offline suite locally without configuring `DATAPILOT_TEST_DATABASE_URL` in either `.env`/`.env.test`/`.env.test.local` or the process environment
- **THEN** PostgreSQL-dependent tests are skipped and all other tests still run

#### Scenario: Local run resolves .env.test automatically
- **WHEN** a developer defines a valid `DATAPILOT_TEST_DATABASE_URL` in `.env.test` (or `.env`) locally
- **THEN** pytest MUST automatically load it and execute PostgreSQL storage tests

#### Scenario: Full Alembic downgrade roundtrip succeeds cleanly
- **WHEN** PostgreSQL storage tests execute the migration roundtrip test
- **THEN** Alembic MUST downgrade cleanly from `head` to `base` and re-upgrade to `head` without errors, leaving the schema at `head` even if an assertion fails

### Requirement: Frontend static typecheck and production build gate
The CI workflow SHALL include a `web-quality` job running on Node 22 and `pnpm` that installs frontend dependencies with `--frozen-lockfile` in `web/` and verifies ESLint (`pnpm lint`), TypeScript type checking (`pnpm typecheck`), offline frontend unit and React component tests (`pnpm test`), and Vite production bundling (`pnpm build`) on pull requests and branch pushes targeting `master` or `dev`.

#### Scenario: TypeScript error or broken Vite build fails CI
- **WHEN** a pull request introduces a TypeScript type error or import/build failure inside `web/src/`
- **THEN** the `web-quality` CI job exits non-zero and blocks merge

#### Scenario: ESLint violation fails CI
- **WHEN** a pull request introduces an ESLint violation (including React Hooks rule violations) inside `web/src/` or `web/e2e/`
- **THEN** the `web-quality` CI job fails on `pnpm lint` and blocks merge

#### Scenario: Failing frontend vitest unit or component test fails CI
- **WHEN** a pull request breaks an offline `vitest` unit test or React Testing Library component test in `web/`
- **THEN** the `web-quality` CI job fails on `pnpm test` and blocks merge

#### Scenario: Valid frontend commit passes web-quality job
- **WHEN** a commit with a valid `web/pnpm-lock.yaml`, clean ESLint and TypeScript checks, passing `vitest` tests, and valid Vite bundle runs CI
- **THEN** the `web-quality` job completes with exit code `0`

### Requirement: Headless Chromium frontend E2E smoke gate
The CI workflow SHALL include a parallel `web-e2e` job running on Node 22 and `pnpm` that installs locked frontend dependencies, caches and ensures the Playwright Chromium browser binary using immutable SHA-pinned Actions, and runs deterministic offline browser smoke tests (`pnpm --dir web test:e2e`) with mocked `/api/v1/*` HTTP and SSE responses covering core workbench rendering and interaction flows.

#### Scenario: Broken workbench rendering or real-browser interaction fails web-e2e CI job
- **WHEN** a pull request breaks real-browser rendering, ECharts canvas layout, or core fast/deep workbench interaction flows in `web/`
- **THEN** the `web-e2e` CI job MUST fail before merge without requiring live LLM or warehouse credentials

#### Scenario: Healthy frontend passes web-e2e CI job offline
- **WHEN** a pull request preserves fast-mode chart/table rendering and deep-mode `waiting_user` outline confirmation, resume, and `judge_result` banner rendering
- **THEN** the `web-e2e` CI job MUST exit with code `0`
