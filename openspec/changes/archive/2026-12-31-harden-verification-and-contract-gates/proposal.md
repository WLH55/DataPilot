# Proposal

## Why

An end-to-end audit of DataPilot's automated verification framework surfaced four concrete gaps that allow regressions to slip past local checks or PR review: (1) local `scripts/verify.py` silently passes when `DATAPILOT_TEST_DATABASE_URL` is unset even though 48 PostgreSQL storage/migration tests across 10 files are skipped (and `tests/conftest.py` never loads `.env.test`/`.env` nor guards against truncating a non-test database); (2) `.github/risk-rules.json` misses critical data-execution, auth/session-security, and guardrail-test files from `red_patterns` (classifying edits to `test_architecture_boundaries.py` as `risk:green`); (3) the frontend has zero React component or real-browser E2E tests, no ESLint, and no automated REST/SSE contract alignment against backend Pydantic/dataclass schemas (two minor field drifts already exist); and (4) CI lacks a coverage floor, local secret scanning, full Alembic downgrade verification, dynamic table truncation, and frontend Dependabot coverage.

## What Changes

- **Local PostgreSQL Test Visibility, Safety & Smart Gating (`tests/conftest.py`, `scripts/verify.py`)**:
  - Update `tests/conftest.py` to auto-load `DATAPILOT_TEST_DATABASE_URL` via `load_env_mapping(app_env="test")` (`.env` -> `.env.test` -> `.env.test.local` -> `os.environ`, skipping `.env.local`), enforce a fail-closed check rejecting any database URL whose target database name does not contain `test` (case-insensitive) before Alembic upgrade or `TRUNCATE`, and replace the hardcoded 11-table `TRUNCATE` list with dynamic discovery from `datapilot.db.tables.metadata.sorted_tables`.
  - Add a PG-backed full Alembic downgrade roundtrip test (`upgrade head` -> `downgrade base` -> `upgrade head`) covering all revisions (`rev_0001` through latest) with `try/finally` restoration to `head`.
  - Update `scripts/verify.py` to parse and print pytest `passed`/`skipped` counts in the evidence card, emit a prominent `WARNING` whenever `skipped > 0`, add `--require-pg` and `--e2e` CLI flags, and fail `pytest (offline)` whenever `skipped > 0` AND (`--require-pg` is set OR any changed file touches PG-dependent paths: `db/`, `memory/`, `api/`, `semantic/*store*/retriever/embeddings/cli`, or `tests/conftest.py`). Enforce `--cov-fail-under=80` locally only when `--require-pg` is set or `skipped == 0`.
- **PR Risk-Triage Red-Zone Hardening & Local Secret Scanning (`.github/risk-rules.json`, `tests/unit/test_architecture_boundaries.py`, `tests/unit/test_verify_script.py`)**:
  - Add 9 exact high-risk paths to `red_patterns` in `.github/risk-rules.json`: `src/datapilot/data/duckdb_executor.py`, `src/datapilot/data/executor.py`, `src/datapilot/data/parquet_store.py`, `src/datapilot/api/deps.py`, `src/datapilot/api/settings.py`, `src/datapilot/memory/session_store.py`, `tests/unit/test_architecture_boundaries.py`, `tests/conftest.py`, and `scripts/verify.py` (preserving existing `^src/datapilot/data/.*sandbox` and keeping ordinary API routes in `yellow`).
  - Generalize high-confidence secret regex scanning into `tests/unit/test_architecture_boundaries.py` across repository source, test, web, deploy, eval, script, and workflow files (with clean synthetic-fixture handling and a self-test) so leaked credentials fail locally before commit.
- **Cross-Stack REST & SSE Contract Alignment (`tests/unit/test_api_contracts.py`, `web/src/lib/types.ts`, `src/datapilot/api/schemas.py`)**:
  - Add lightweight offline unit test `tests/unit/test_api_contracts.py` verifying field-name alignment between core backend Pydantic models (`api/schemas.py`) + nested `core/contracts.py` models and TypeScript interfaces in `web/src/lib/types.ts`, plus exact alignment between backend `AgentEventKind` and frontend `AgentStreamEventKind`.
  - Reconcile existing field drifts on `ObjectRowsResponse` (`session_id`) and `ReportListItem` (`domain_code`).
- **Dual-Layer Frontend Testing, ESLint & CI Gates (`web/`, `.github/workflows/ci.yml`, `.github/dependabot.yml`)**:
  - Add lightweight ESLint flat config (`web/eslint.config.js` with TypeScript and React Hooks rules) and `"lint"` script in `web/package.json`, wired into CI `web-quality` and local `scripts/verify.py` (when `web/` changes).
  - Add Vitest + `@testing-library/react` + `@testing-library/user-event` + `@testing-library/jest-dom` + `jsdom` component tests covering core workbench flows (dual-mode switcher, mocked SSE streaming, `waiting_user` outline confirmation/cancel, `JudgeReviewBanner`, `ReportCanvas` `replace_previous` chart replacement, and 401 auth dialog).
  - Add `@playwright/test` headless Chromium E2E smoke suite (`web/playwright.config.ts`, `web/e2e/workbench.spec.ts`, `"test:e2e"` script) using deterministic `page.route("**/api/v1/**", ...)` mocks (zero live LLM/Doris credentials). Run automatically in a new parallel CI job `web-e2e` (with 40-char SHA-pinned `actions/cache`) and on demand locally via `scripts/verify.py --e2e`.
  - Add `--cov-fail-under=80` to CI `quality` job and add weekly `npm` Dependabot monitoring for `/web` in `.github/dependabot.yml`.
- **Explicit Non-Goals & Archive Ordering**:
  - Live Doris/MySQL integration tests (`-m integration`) and the 44-case LLM evaluation suite (`-m eval`) remain outside offline CI. No OpenAPI-to-TypeScript codegen rewrite is introduced.
  - **Archive Ordering Note**: Complete Spec C (`add-visualization-workbench-and-sse-stream`) modifies `deterministic-verification-baseline` and `ci-quality-pipeline` (`pnpm test`); archive Spec C before archiving this change so shared capability deltas merge cleanly into `openspec/specs/`.

## Capabilities

### New Capabilities
- *(None — all requirements extend existing verification, CI, and supply-chain capabilities.)*

### Modified Capabilities
- `deterministic-verification-baseline`: Add 9 high-risk paths to `.github/risk-rules.json` `red_patterns`, upgrade `scripts/verify.py` with pytest `passed/skipped` visibility, smart PG skip gating (`--require-pg`), conditional `--cov-fail-under=80`, `web lint`, and on-demand `--e2e`, add repo-wide local secret regex scanning to `test_architecture_boundaries.py`, and add offline cross-stack REST/SSE contract alignment (`test_api_contracts.py`).
- `ci-quality-pipeline`: Enforce `--cov-fail-under=80` in CI `quality`, harden `tests/conftest.py` (`.env.test`/`.env` auto-loading, fail-closed `test` DB-name guard, dynamic `metadata.sorted_tables` TRUNCATE) plus full Alembic downgrade roundtrip testing, add `pnpm lint` and React component tests to `web-quality`, and add a parallel `web-e2e` headless Chromium smoke job.
- `supply-chain-governance`: Extend `.github/dependabot.yml` to cover the `npm` ecosystem for `/web` alongside `uv` and `github-actions`, while keeping all new workflow Actions pinned to immutable 40-character Git commit SHAs.

## Impact

- **Backend & Verification**: `tests/conftest.py`, `scripts/verify.py`, `tests/unit/test_verify_script.py`, `tests/unit/test_architecture_boundaries.py`, `tests/unit/test_api_contracts.py` (new), `tests/unit/test_pg_session_store.py` (or `test_db_migrations.py`), `src/datapilot/api/schemas.py` (drift reconciliation), and any early Alembic downgrade scripts if fixes are needed during roundtrip verification. Zero new Python dependencies.
- **Frontend**: `web/package.json`, `web/pnpm-lock.yaml`, `web/eslint.config.js` (new), `web/playwright.config.ts` (new), `web/src/lib/types.ts` (drift reconciliation), `web/src/**/*.test.tsx` (new React component tests), `web/e2e/workbench.spec.ts` (new). New frontend devDependencies only (`eslint`, `@eslint/js`, `typescript-eslint`, `eslint-plugin-react-hooks`, `globals`, `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`, `jsdom`, `@playwright/test`).
- **CI / Governance**: `.github/risk-rules.json`, `.github/workflows/ci.yml`, `.github/dependabot.yml`.
