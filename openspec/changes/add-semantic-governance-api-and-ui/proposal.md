## Why

Specs 1–4 built the full semantic layer backend—PostgreSQL 17 asset storage, immutable domain releases, Doris/MySQL metadata sync, watermarks, join probes, 1-day smoke previews, schema drift monitoring, hybrid BM25+pgvector retrieval, and SQL AST guardrails with front-of-house Chinese translation—but every operation is currently CLI-only. Data engineers and business analysts need a real HTTP governance service and a 6-page visual wizard console to manage datasources, sync tables, verify joins, publish/rollback releases, review exploratory proposals, and test retrieval and SQL guardrails directly in the browser.

## What Changes

- **PostgreSQL proposal inbox (`semantic_proposals`, Alembic `0005`)**: Add a thin `semantic_proposals` table and `SemanticProposalStore` so yellow-lane exploratory calculations can be submitted as `pending` proposals and reviewed (`approved` / `rejected`) before writing into `semantic_assets`, upholding the invariant that single ad-hoc feedback never mutates the live semantic layer automatically.
- **FastAPI governance REST service (`src/datapilot/api/`)**: Expose `/api/v1/semantic/...` endpoints wrapping existing `SemanticAssetStore`, `WarehouseSyncStore`, `SemanticProposalStore`, `SemanticRetriever`, and `SafeQueryExecutor` without duplicating business or guardrail logic. Include:
  - Single-dependency lightweight admin token auth (`DATAPILOT_ADMIN_TOKEN`, with explicit local-dev opt-in bypass `DATAPILOT_DEV_ALLOW_ANONYMOUS`) plus required `X-Actor` attribution header for writes, designed as a drop-in seam for future SSO/RBAC.
  - Optional background `asyncio` scheduler for periodic schema drift patrol and watermark refresh, coordinated via PostgreSQL `pg_try_advisory_lock` and disabled by default (`interval = 0`).
  - Auto-generation of safe `CodeStr` identifiers when creating domains, metrics, rules, or verified queries with an empty `code`.
  - Retrieval and guarded SQL playground endpoints (`retrieve`, `expand-table`, `join-paths`, `check-sql`, `run-sql`) that enforce `SafeQueryExecutor` fail-closed guardrails.
- **6-page visual governance console (`web/`)**: Clean legacy untracked scaffold caches in `web/`, add frontend ignore patterns to `.gitignore`, and build a `Vite + React + TypeScript + Tailwind CSS + shadcn/ui + TanStack Query + pnpm` SPA with six wizard pages:
  1. Domains & Datasources dashboard (active `vN`, quick rollback, drift badge, Doris/MySQL management, patrol & watermark triggers)
  2. Tables & Columns Sync (preview-first sync modal, logical `view_sql` registration, collapsed physical types by default, Chinese business names, `unit`, additivity, privacy, `rls_dimension`, watermarks)
  3. Join Network (visual dropdown pairing, Chinese business notes, one-click live join probe)
  4. Metrics (single-table `routes[]` & cross-table dependencies/reference SQL, impact-analysis dialog before edit/disable, 1-day smoke preview cards)
  5. Rules, Value Anchors & Verified Queries (3-tab editor with optional auto-generated codes)
  6. Lint, Publish/Rollback, YAML Import/Export, Proposal Inbox & Retrieval/SQL Guardrail Playground (including one-click "Propose to Semantic Layer" from yellow-lane SQL results)
- **Frontend verification gates**: Add a `web-quality` CI job (`pnpm install --frozen-lockfile`, `pnpm typecheck`, `pnpm build`) in `.github/workflows/ci.yml` and conditional frontend checks in `scripts/verify.py` whenever `web/` changes.
- **Architecture documentation alignment**: Update `docs/08-datapilot-project-structure-and-tech-stack.md` §3.2 to reflect the confirmed `Vite + React` frontend stack.

### Out of Scope

- Layer 3 conversational AI Data Agent, LangGraph workflow, SSE chat streaming, and ECharts report canvas.
- Enterprise SSO (`authlib`), local user/password accounts, or fine-grained per-user RBAC administration tables.
- Event Calendar asset type (`events`, deferred past Phase 1).
- Modifying `data/guardrails/` core validation rules or adding raw unguarded warehouse query endpoints.

## Capabilities

### New Capabilities
- `semantic-governance-api`: FastAPI governance REST API, lightweight admin-token + `X-Actor` auth boundary, `semantic_proposals` persistence and approval workflow, optional PostgreSQL advisory-locked background patrol scheduler, and guarded retrieval/SQL playground endpoints.
- `semantic-governance-ui`: Six-page `Vite + React + TypeScript + Tailwind CSS + shadcn/ui` semantic governance wizard console (`web/`) covering domains/datasources, preview-first table sync, join probes, metrics with impact/smoke previews, rules/value-anchors/verified-queries, and publish/rollback/YAML/proposals/playground workflows.

### Modified Capabilities
- `ci-quality-pipeline`: Add a `web-quality` GitHub Actions job enforcing `pnpm install --frozen-lockfile`, TypeScript type checking, and Vite production builds.
- `deterministic-verification-baseline`: Extend `scripts/verify.py` to conditionally execute frontend `pnpm typecheck` and `pnpm build` when `web/` files are modified and include those results in the Markdown evidence card.

## Impact

- **Database & migrations (`risk:red`)**: `src/datapilot/db/tables.py`, new Alembic revision `0005_add_semantic_proposals.py`.
- **Dependencies & container (`risk:red`)**: `pyproject.toml`, `uv.lock` (`fastapi`, `uvicorn[standard]`, `pydantic-settings`; dev `httpx`), `Dockerfile` runtime `CMD`.
- **CI & local verification (`risk:red` / `yellow`)**: `.github/workflows/ci.yml`, `scripts/verify.py`, `.gitignore`.
- **Backend application**: `src/datapilot/semantic/proposal_store.py`, `src/datapilot/api/` (`settings.py`, `deps.py`, `scheduler.py`, `schemas.py`, `app.py`, `routes/*.py`), offline & live API tests under `tests/unit/` and `tests/integration/`.
- **Frontend application**: `web/` (`package.json`, `pnpm-lock.yaml`, `tsconfig.json`, `vite.config.ts`, `index.html`, `src/**`) complying with `test_web_safety_boundaries` (no `eval`, `new Function`, or `dangerouslySetInnerHTML`).
- **Docs**: `docs/08-datapilot-project-structure-and-tech-stack.md` (§3.2 frontend stack note).
