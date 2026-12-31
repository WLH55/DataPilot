# Design

## Context

See `proposal.md` for motivation and scope. DataPilot already provides:
- Unified multi-environment dotenv loading via `load_env_mapping(app_env="test")` in `src/datapilot/core/env.py` (reads `.env` -> `.env.test` -> `.env.test.local` -> `os.environ`, intentionally skipping `.env.local`).
- Shared risk rules in `.github/risk-rules.json` consumed by both `scripts/verify.py` and `.github/workflows/pr-risk-triage.yml`.
- Deterministic AST/file boundary tests in `tests/unit/test_architecture_boundaries.py` and narrow baseline secret checks in `tests/unit/test_investment_analysis_pack.py`.
- SQLAlchemy Core `metadata` in `src/datapilot/db/tables.py` (11 tables) and Alembic migrations `rev_0001` through `rev_0008`.
- FastAPI schemas in `src/datapilot/api/schemas.py`, zero-framework contracts in `src/datapilot/core/contracts.py`, and frontend TypeScript interfaces in `web/src/lib/types.ts`.
- Frontend Vitest test runner (`web/package.json`) with 24 pure-function unit tests across 5 files and GitHub Actions CI (`quality`, `web-quality`, `secret-scan`, `workflow-lint`, `docker-check`).

Constraints:
- `src/datapilot/core/` must remain within its strict import whitelist; `web/src/` must remain free of `eval(`, `new Function`, and `dangerouslySetInnerHTML`.
- All third-party GitHub Actions in `.github/workflows/*.yml` MUST remain pinned to immutable 40-character Git commit SHAs with trailing version comments (`supply-chain-governance`).
- Live Doris/MySQL integration tests (`-m integration`) and the 44-case LLM evaluation suite (`-m eval`) remain outside offline CI.

## Goals / Non-Goals

**Goals:**
- Eliminate silent local skips of PostgreSQL storage/migration tests while preserving fast local workflows for purely non-DB edits and protecting dev/prod databases from accidental truncation.
- Close every identified red-zone gap in `.github/risk-rules.json` without causing review fatigue on ordinary business routes.
- Catch backend-to-frontend REST and SSE contract drift inside `<1s` offline Python pytest—even on backend-only changes.
- Deliver dual-layer frontend verification (fast ESLint + React Testing Library component tests in `web-quality` and local `verify.py`, plus deterministic offline Playwright Chromium E2E smoke in CI `web-e2e` and local `verify.py --e2e`).
- Enforce an 80% Python coverage floor in CI (and locally when PG tests execute), local repo-wide secret scanning, full Alembic downgrade verification, and weekly Dependabot monitoring for `/web`.

**Non-Goals:**
- Rewriting all backend FastAPI routes with strict `response_model` declarations or adopting OpenAPI-to-TypeScript code generation (`openapi-typescript`).
- Running live Doris/MySQL or real LLM API calls inside offline CI or Playwright E2E.

## Decisions

### Decision 1: `tests/conftest.py` Env Loading, Fail-Closed DB-Name Guard, Dynamic `TRUNCATE` & Full Alembic Roundtrip
- **Choice**:
  - In `_resolve_test_db_url()`, resolve `DATAPILOT_TEST_DATABASE_URL` via `load_env_mapping(app_env="test", base_dir=REPO_ROOT)` so `.env.test` / `.env.test.local` / `.env` work automatically while process `os.environ` still overrides them and `.env.local` is skipped. Preserve the existing CI fail-closed behavior (`GITHUB_ACTIONS == "true"` calls `pytest.fail(...)` when unset).
  - Validate the parsed URL database name via SQLAlchemy `make_url(normalized).database`: if `database` is missing or `"test"` is not in `database.lower()`, call `pytest.fail(...)` immediately before running Alembic or `TRUNCATE`.
  - In `pg_engine`, replace the hardcoded 11-table `TRUNCATE` string with `[t.name for t in reversed(metadata.sorted_tables)]` (using quoted identifiers with `RESTART IDENTITY CASCADE`) so any future table added to `db/tables.py` is automatically cleaned.
  - Add a PG-backed Alembic roundtrip test (`tests/unit/test_db_migrations.py`) running `command.upgrade(cfg, "head")` -> `command.downgrade(cfg, "base")` -> `command.upgrade(cfg, "head")` wrapped in `try/finally` that always restores `head` so subsequent tests never observe a partially migrated schema. Audit and fix any broken downgrade logic in `rev_0001`..`rev_0006` discovered during implementation.
- **Rationale / Alternatives**: Relying solely on shell env vars caused 48 PG tests to skip silently whenever developers ran `scripts/verify.py` in a fresh terminal. Hardcoding table names in `TRUNCATE` risks cross-test pollution when adding tables. Checking `"test" in db_name.lower()` is simple, zero-dependency, and prevents catastrophic local dev DB wipes.

### Decision 2: `scripts/verify.py` Pytest Outcome Parsing, Smart PG Gating, Conditional Coverage Floor & `--e2e`
- **Choice**:
  - Parse pytest's terminal summary line (e.g. `268 passed, 48 skipped, 10 deselected in 38.26s`) to extract `passed`, `skipped`, `failed`, and `deselected` counts in addition to `TOTAL ... XX%` coverage, and render them in the check detail (e.g. `268 passed, 48 skipped, coverage 73%`).
  - Whenever `skipped > 0`, always emit a visible `WARNING` line in the evidence card.
  - Define PG-sensitive path regexes (`PG_SENSITIVE_PATTERNS`):
    - `^src/datapilot/db/`
    - `^src/datapilot/memory/`
    - `^src/datapilot/api/`
    - `^src/datapilot/semantic/(?:.*store.*|retriever|embeddings|cli)\.py$`
    - `^tests/conftest\.py$`
  - Add CLI flags `--require-pg` and `--e2e`.
    - When `skipped > 0` AND (`--require-pg` is set OR any changed file matches `PG_SENSITIVE_PATTERNS`), mark `pytest (offline)` as `passed=False`, print remediation guidance (`DATAPILOT_TEST_DATABASE_URL` in `.env.test` + start PG), and return exit code `1`.
    - When `--require-pg` is set, pass `--cov-fail-under=80` directly to pytest; when `--require-pg` is omitted, enforce `coverage >= 80%` post-hoc only if `skipped == 0` so local no-PG runs (~73% with 48 skipped) do not false-fail on docs/web edits.
  - When `web/` files change, run `web lint` (`pnpm --dir web lint`), `web typecheck`, `web test`, and `web build` in order. Only append `web e2e` (`pnpm --dir web test:e2e`) when `--e2e` is explicitly passed; if it fails with a missing browser executable message, append a clear hint: `Run: pnpm --dir web exec playwright install chromium`.
- **Rationale / Alternatives**: Blocking every docs-only local change when Docker PG isn't running creates friction, while silently passing PG skips on `db/` or `session_store.py` edits hides real breakage. Smart gating plus explicit `--require-pg` gives the best of both worlds. Keeping `--e2e` on demand locally avoids adding 20s + Chromium download friction to minor CSS tweaks while CI enforces E2E on every PR.

### Decision 3: `.github/risk-rules.json` Exact 9-Path Red-Zone Expansion
- **Choice**: Add exactly 9 regex patterns to `red_patterns` (retaining `^src/datapilot/data/.*sandbox`):
  - Data isolation & execution: `^src/datapilot/data/duckdb_executor\.py$`, `^src/datapilot/data/executor\.py$`, `^src/datapilot/data/parquet_store\.py$`
  - Auth & session isolation: `^src/datapilot/api/deps\.py$`, `^src/datapilot/api/settings\.py$`, `^src/datapilot/memory/session_store\.py$`
  - Verification guardrails: `^tests/unit/test_architecture_boundaries\.py$`, `^tests/conftest\.py$`, `^scripts/verify\.py$`
- **Rationale / Alternatives**: Because `classify_path` and `pr-risk-triage.yml` evaluate `red` before `green`, adding `test_architecture_boundaries.py` and `conftest.py` to `red_patterns` immediately closes the loophole where weakening guardrails looked like a `risk:green` test change. Leaving `src/datapilot/api/routes/*` in `yellow` avoids triggering mandatory red-tier review on routine endpoint additions.

### Decision 4: Lightweight Cross-Stack REST & SSE Contract Test (`tests/unit/test_api_contracts.py`)
- **Choice**:
  - Inspect backend models programmatically (Pydantic `.model_fields.keys()` for `api/schemas.py` models, `dataclasses.fields(...)` for `core/contracts.py` dataclasses, and `typing.get_args(AgentEventKind)` for SSE event kinds).
  - Parse exported `export interface <Name> { ... }` property names and `export type AgentStreamEventKind = ...` union string literals from `web/src/lib/types.ts` using a small, deterministic stdlib regex/brace-matching parser in `tests/unit/test_api_contracts.py` (zero Node subprocess needed inside pytest, `<1s` runtime).
  - Covered models:
    - REST (`api/schemas.py`): `AgentAskRequest` <-> `AgentAskStreamRequest`, `ObjectRowsResponse`, `SessionListItem`, `SessionListResponse`, `ReportListItem`, `ReportListResponse`, `AgentSessionDetailResponse` <-> `SessionDetail`, `HealthResponse`.
    - Core nested contracts (`core/contracts.py` & `core/visualization.py`): `PendingAsk`, `JudgeIssue`, `JudgeReview`, `ColumnDisplayMeta`, `DataObjectMeta`, `ReportBlock`, `ChartSpec`.
    - SSE events: `AgentEventKind` (plus `"final"` / `"error"` wire events emitted by `api/routes/agent.py`) <-> `AgentStreamEventKind`.
  - Reconcile existing field drifts during apply:
    - Add `session_id?: string` (matching `ObjectRowsResponse.session_id`) to `web/src/lib/types.ts`.
    - Reconcile `ReportListItem.domain_code` (either remove unused `domain_code` from frontend `ReportListItem` if unreferenced, or expose it in backend `ReportListItem` if used by `WorkbenchPage.tsx`—verify actual UI usage during apply).
    - Check `SessionListResponse` / `ReportListResponse` optional pagination fields (`limit`, `offset`) and align cleanly.
- **Rationale / Alternatives**: Avoids a heavy OpenAPI codegen migration while covering nested `dict[str, Any]` payloads and SSE event names that OpenAPI cannot express, and catches drift even when only Python files are modified.

### Decision 5: Repo-Wide Local Static Secret Scanning in `tests/unit/test_architecture_boundaries.py`
- **Choice**:
  - Add a deterministic repo-wide secret scanner test (`test_no_hardcoded_secrets_in_repository`) to `tests/unit/test_architecture_boundaries.py` scanning UTF-8 text files under `src/`, `tests/`, `web/src/`, `deploy/`, `evals/`, `scripts/`, and `.github/` (skipping binaries, lockfiles, `.env.example`, and `node_modules`).
  - Use high-precision patterns targeting real leaked credentials (e.g., `AQ\.[A-Za-z0-9_-]{20,}`, `AIza[0-9A-Za-z_-]{20,}`, `\bsk-(?:proj-|live-|ant-)?[A-Za-z0-9_-]{20,}`, `ghp_[A-Za-z0-9]{30,}`, `-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----`, and non-placeholder hardcoded password assignments in non-test runtime code) while supporting an explicit inline comment marker (`# secret-scan: allow-test-fixture` or `// secret-scan: allow-test-fixture`) ONLY for intentional synthetic test strings in `tests/` so zero false positives occur on existing mock keys (such as `test_llm_chat.py` or `test_architecture_boundaries.py` self-tests).
  - Include a unit self-test in `test_architecture_boundaries.py` verifying every pattern triggers on synthetic violations written under `tmp_path`.
- **Rationale / Alternatives**: Complements GitHub CI Gitleaks by catching accidental leaks locally in ~0.2s before they ever enter local Git history.

### Decision 6: Frontend ESLint, Vitest Component Tests & Offline Playwright E2E (`web/`, `.github/workflows/ci.yml`)
- **Choice**:
  - **ESLint**: Add ESLint v9 flat config (`web/eslint.config.js`) using `@eslint/js`, `typescript-eslint`, `eslint-plugin-react-hooks`, and `globals`; add `"lint": "eslint src e2e"` to `web/package.json`. Wire `pnpm --dir web lint` into CI `web-quality` and `scripts/verify.py`.
  - **Vitest Component Tests**: Add `@testing-library/react`, `@testing-library/user-event`, `@testing-library/jest-dom`, and `jsdom` to `web/package.json` devDependencies; configure Vitest in `web/vite.config.ts` (or `web/vitest.config.ts`) so `*.test.tsx` uses `jsdom` (with `e2e/` excluded from Vitest so Playwright specs are never picked up by Vitest). Add focused component tests covering `WorkbenchPage`, `JudgeReviewBanner`, `ReportCanvas` (`replace_previous` chart replacement), and `waiting_user` outline confirmation / cancel-ask / 401 unlock flows with mocked fetch/SSE streams.
  - **Playwright E2E Smoke**: Add `@playwright/test`, `web/playwright.config.ts`, `web/e2e/workbench.spec.ts`, and `"test:e2e": "playwright test"` in `web/package.json`. Configure `webServer` to serve `pnpm build && pnpm preview` (or `pnpm dev` on an ephemeral/dedicated port `4173`) and intercept `/api/v1/**` via `page.route(...)` with deterministic JSON/SSE fixtures. Cover two core smoke tests: (1) fast-mode question rendering a real ECharts canvas with non-zero width/height and table toggle; (2) deep-mode `waiting_user` outline card -> user confirmation -> `judge_result` banner + replaced chart block.
  - **CI `web-e2e` Job**: Add a parallel `web-e2e` job in `.github/workflows/ci.yml` (`permissions: { contents: read }`) that installs pnpm deps, caches `~/.cache/ms-playwright` via a 40-char SHA-pinned `actions/cache`, runs `pnpm --dir web exec playwright install chromium --with-deps` (or `install chromium` on `ubuntu-latest`), and runs `pnpm --dir web test:e2e`.
- **Rationale / Alternatives**: Splitting `web-e2e` into a parallel CI job prevents browser setup from slowing down fast `quality` or `web-quality` feedback, while deterministic `page.route` mocking eliminates live-API flakiness and secret exposure on PRs.

### Decision 7: CI Coverage Floor & Dependabot `/web` Coverage
- **Choice**:
  - Add `--cov-fail-under=80` to the pytest command in `.github/workflows/ci.yml` `quality` job (where PG 17 executes all 316 offline tests, yielding well above 80% coverage).
  - Add an `npm` ecosystem block (`directory: "/web"`, weekly Monday, `open-pull-requests-limit: 5`) to `.github/dependabot.yml`.
- **Rationale**: Simple, high-signal guardrails with zero runtime overhead.

## Risks / Trade-offs

- **[Risk] Early Alembic revisions (`rev_0001`..`rev_0006`) may fail `downgrade base` due to pgvector extension or constraint drop ordering** -> Mitigation: Audit all 8 migration files during implementation and fix any downgrade defects while preserving idempotency; wrap the roundtrip test in `try/finally` to always restore `head`.
- **[Risk] Repo-wide secret regex scanner causes false positives on mock tokens in `tests/unit/test_llm_chat.py` or `tests/unit/test_governance_api.py`** -> Mitigation: Scope broad `password=` patterns away from synthetic unit-test fixtures or require explicit `# secret-scan: allow-test-fixture` annotations on deliberate fake credentials, verified by running the full offline suite.
- **[Risk] Vitest picks up `web/e2e/*.spec.ts` or ESLint flags existing `web/src/` hooks issues** -> Mitigation: Explicitly exclude `e2e/**` in Vitest config; fix any genuine React Hooks lint issues surfaced in `web/src/` during apply.
- **[Risk] Playwright Chromium binary download slows CI if cache misses** -> Mitigation: Run `web-e2e` as a parallel CI job with `actions/cache` keyed on `web/pnpm-lock.yaml` and pinned to a verified 40-char immutable Git commit SHA.
- **[Risk] Shared capability delta overlap with unarchived Spec C (`add-visualization-workbench-and-sse-stream`)** -> Mitigation: Preserve all Spec C `pnpm test` clauses in this change's `MODIFIED Requirements` and archive Spec C before archiving this change.

## Migration Plan

1. Archive completed Spec C (`add-visualization-workbench-and-sse-stream`) before archiving this change so `deterministic-verification-baseline` and `ci-quality-pipeline` deltas merge cleanly into `openspec/specs/`.
2. Local developers wishing to run PostgreSQL storage tests locally add `DATAPILOT_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/datapilot_test` to `.env.test` (gitignored); optional local Playwright E2E requires a one-time `pnpm --dir web exec playwright install chromium`.
3. Rollback is straightforward: all changes are confined to test fixtures, verification scripts, CI workflows, and frontend devDependencies with zero production database schema changes.
