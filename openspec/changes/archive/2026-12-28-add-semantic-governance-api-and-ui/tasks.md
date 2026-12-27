## 1. Database Schema, Proposal Store & Python Dependencies

- [x] 1.1 Add `fastapi`, `uvicorn[standard]`, and `pydantic-settings` to runtime dependencies and `httpx` to dev dependencies in `pyproject.toml`, update `uv.lock`, and update `Dockerfile` default runtime `CMD` to start the FastAPI server via `uvicorn datapilot.api.app:create_app --factory`.
- [x] 1.2 Add `semantic_proposals` table definition to `src/datapilot/db/tables.py` and create Alembic migration `0005_add_semantic_proposals.py` with status/type check constraints and domain/status indexes (`upgrade` and `downgrade`).
- [x] 1.3 Implement `src/datapilot/semantic/proposal_store.py` (`SemanticProposalStore`, `ProposalInput`, `StoredProposal`) supporting create, get, list (filterable by `domain_code` / `status`), atomic approve (validating draft payload, auto-generating blank `code` if needed, upserting into `semantic_assets`, marking `approved` with `applied_asset_key` and guarding against duplicate approval via `409`/conflict error), and atomic reject.

## 2. FastAPI Governance Core & Scheduler

- [x] 2.1 Create `src/datapilot/api/settings.py` (`ApiSettings` via `pydantic-settings`) and `src/datapilot/api/deps.py` holding shared store/retriever/executor state, single replaceable `require_admin_auth` dependency (`hmac.compare_digest` with fail-closed `503` unless `DATAPILOT_DEV_ALLOW_ANONYMOUS=true`), `require_actor` header extractor (`X-Actor`), and centralized exception-to-HTTP error mapping (`400`/`401`/`404`/`409`/`422`/`503`).
- [x] 2.2 Implement `src/datapilot/api/scheduler.py` for the optional `asyncio` periodic schema drift patrol and watermark refresh loop (`DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES`, default `0` = off) using PostgreSQL `pg_try_advisory_lock` to prevent overlapping multi-worker runs.
- [x] 2.3 Create `src/datapilot/api/schemas.py` with typed Pydantic v2 request/response DTOs and a safe `CodeStr` auto-generator helper for blank `code` fields on domain/metric/rule/verified_query creation.
- [x] 2.4 Create `src/datapilot/api/app.py` (`create_app(settings=...)`) wiring FastAPI lifespan (engine/stores/scheduler startup & shutdown), CORS middleware, `/api/v1/health`, and all governance route routers.

## 3. FastAPI Governance & Playground Routes

- [x] 3.1 Implement `src/datapilot/api/routes/datasources.py`: datasource list/get/upsert/enable/disable/test-connection (never leaking passwords), preview-first table sync (`preview=true/false`), table state listing, watermark refresh, manual drift patrol, and drift issue listing.
- [x] 3.2 Implement `src/datapilot/api/routes/assets.py`: domain summary list (active version `vN`, active asset counts, open drift counts), 8-type semantic asset list/get/upsert/enable/disable with blank `code` auto-generation, read-only impact analysis (`GET /impact`), and live join probe (`POST /joins/probe`).
- [x] 3.3 Implement `src/datapilot/api/routes/releases.py`: domain 4-check static lint, 1-day partition smoke preview, release publish (`422` with issues on lint failure), release history list and snapshot inspection, 0-second rollback, YAML import (`preview=true/false`) and export, and manual embedding sync/rebuild.
- [x] 3.4 Implement `src/datapilot/api/routes/proposals.py` (create, list, approve, reject yellow-lane exploratory proposals) and `src/datapilot/api/routes/playground.py` (`retrieve`, `expand-table`, `join-paths`, `check-sql`, `run-sql` strictly enforcing `SafeQueryExecutor` with bounded `max_rows <= 500` and zero unguarded SQL execution).

## 4. Backend API Tests

- [x] 4.1 Add `tests/unit/test_proposal_store.py` covering `semantic_proposals` persistence, approve-to-`semantic_assets` transition, reject workflow, and concurrent/duplicate decision conflict handling.
- [x] 4.2 Add `tests/unit/test_governance_api.py` (using FastAPI + `httpx.AsyncClient` `ASGITransport` with PG test DB and stubbed warehouse adapters) verifying auth fail-closed (`503`), bad/missing bearer token (`401`), `X-Actor` requirement (`400`), datasource password redaction, preview-first sync, auto-code generation, impact analysis, join probe, lint/publish/rollback, YAML preview/commit, proposal inbox approve/reject/409, advisory-locked scheduler behavior, and playground guardrail enforcement.
- [x] 4.3 Add `tests/integration/test_governance_api_live_doris.py` (`@pytest.mark.integration`) validating datasource test/sync preview, live join probe, smoke preview, and playground `run-sql` end-to-end against local PostgreSQL 17 and Apache Doris (`tianji_bi`).

## 5. Frontend 6-Page Governance Console (`web/`)

- [x] 5.1 Clean untracked legacy Next.js caches under `web/`, update `.gitignore` with frontend build/dependency ignores, and initialize `web/` with `Vite + React + TypeScript + Tailwind CSS + shadcn/ui` primitives + `React Router` + `TanStack Query` + `pnpm` (`pnpm-lock.yaml`, `/api` dev proxy, `typecheck` and `build` scripts).
- [x] 5.2 Build the shared frontend shell (`web/src/lib/api.ts`, `web/src/components/ui/*`, `web/src/components/Layout.tsx`): 6-step wizard navigation, active domain selector with `vN` badge, `X-Actor` header control, open drift alert pill, `401` admin token unlock modal, and unified Chinese error/toast feedback.
- [x] 5.3 Implement Page 1 (`DomainsPage.tsx` — domain cards with `vN`/drift/rollback modal + datasource CRUD/test/patrol/watermark drawer) and Page 2 (`TablesPage.tsx` — preview-first sync modal, logical `view_sql` form, domain binding, time/RLS/watermark config, and column editor with physical data types collapsed by default).
- [x] 5.4 Implement Page 3 (`JoinsPage.tsx` — dropdown table/column pairing, Chinese notes, one-click live join probe result badge) and Page 4 (`MetricsPage.tsx` — single-table `routes[]` & cross-table metric editor with optional blank `code`, impact analysis confirmation modal before edit/disable, and 1-day smoke preview cards).
- [x] 5.5 Implement Page 5 (`RulesPage.tsx` — 3-tab editor for Business Rules, Value Anchors, and Verified Queries with blank `code` auto-generation) and Page 6 (`PublishPage.tsx` — 4 sub-tabs: Lint & Publish/Rollback/Embeddings, YAML diff preview & export, Proposal Inbox approve/reject, and Retrieval + SQL Guardrail Playground with dual-track Chinese display, green/yellow badges, freshness notices, and one-click "Propose to Semantic Layer").

## 6. CI Gates, Documentation & Final Verification

- [x] 6.1 Update `.github/workflows/ci.yml` to add the `web-quality` job (`pnpm install --frozen-lockfile`, `pnpm typecheck`, `pnpm build`) and update `scripts/verify.py` (plus unit tests for `verify.py`) to run frontend checks conditionally whenever `web/` changes.
- [x] 6.2 Update `docs/08-datapilot-project-structure-and-tech-stack.md` §3.2 to reflect the confirmed `Vite + React` frontend stack.
- [x] 6.3 Run `uv run python scripts/verify.py`, `pnpm --dir web typecheck`, `pnpm --dir web build`, live integration tests (`-m integration`), browser smoke verification of the 6 pages against live local FastAPI + PG + Doris, and a red-tier independent security/semantics review covering touched `risk:red` files (`db/`, `pyproject.toml`, `Dockerfile`, `.github/workflows/ci.yml`, auth/playground boundaries).
