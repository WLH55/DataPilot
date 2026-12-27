## Context

Specs 1–4 implemented the full semantic layer engine in Python under `src/datapilot/semantic/` and `src/datapilot/data/` backed by PostgreSQL 17 (`semantic_assets`, `semantic_domain_releases`, `semantic_active_releases`, `warehouse_datasources`, `warehouse_table_states`, `semantic_drift_issues`, `semantic_embeddings`) and live Doris/MySQL read-only adapters. Currently, all governance operations are accessible only via `python -m datapilot.semantic.cli`. `src/datapilot/api/` contains only an empty `__init__.py`, and `web/` contains only `.gitkeep` plus untracked leftover Next.js cache artifacts (`node_modules/`, `.next/`, `next-env.d.ts`, `tsconfig.tsbuildinfo`) from an earlier experiment.

Constraints from `AGENTS.md`, `docs/08-datapilot-project-structure-and-tech-stack.md`, `docs/10-semantic-layer-design-draft-and-qa.md`, and `tests/unit/test_architecture_boundaries.py`:
- `api/` is a thin Layer 7 transport adapter over `semantic/` and `data/`; it must not duplicate validation/guardrail rules or execute unguarded SQL.
- `core/` remains zero-framework-dependency; `data/guardrails/` remains engine-agnostic; `web/src/` must never contain `eval(`, `new Function`, or `dangerouslySetInnerHTML`.
- Single-turn ad-hoc feedback or exploratory SQL results must never silently mutate live semantic assets.
- All offline checks (`ruff`, `mypy`, `pytest -m "not eval and not integration"`, plus new `web/` typecheck & build) must pass deterministically in CI and locally on Windows PowerShell 5.1.

## Goals / Non-Goals

**Goals:**
- Deliver a complete, production-clean FastAPI governance REST service under `src/datapilot/api/` wrapping Specs 1–4 without logic duplication.
- Add a minimal `semantic_proposals` PostgreSQL table (Alembic `0005`) and `SemanticProposalStore` for reviewing and approving yellow-lane exploratory calculation proposals before they enter `semantic_assets`.
- Provide an optional, default-off `asyncio` background drift patrol & watermark refresh loop coordinated via PostgreSQL advisory locks (`pg_try_advisory_lock`).
- Build a clean, responsive 6-page governance wizard SPA under `web/` (`Vite + React + TypeScript + Tailwind CSS + shadcn/ui + TanStack Query + pnpm`) including a Retrieval & SQL Guardrail Playground wired to one-click yellow-lane proposal submission.
- Extend CI (`.github/workflows/ci.yml`) and `scripts/verify.py` with frontend `typecheck` and `build` checks.

**Non-Goals:**
- Layer 3 conversational AI Data Agent, LangGraph orchestration, SSE streaming chat UI, or ECharts BI report canvas.
- Enterprise SSO (`authlib`), local user/password accounts, or RBAC role administration tables.
- Event Calendar asset type (`events`).
- Rewriting or relaxing any Gate 2 / Gate 2.5 / Gate 3 SQL guardrail rule.

## Decisions

### 1. Single unified Spec 5 delivery (API + 6-page UI together)
- **Decision**: Deliver both `src/datapilot/api/` and `web/` within one OpenSpec change (`add-semantic-governance-api-and-ui`), structured into phased tasks (DB/Proposal Store → FastAPI API & tests → Frontend scaffold & 6 wizard pages → CI/verify.py & full end-to-end verification).
- **Alternatives considered**: Splitting into Spec 5-A (API) and Spec 5-B (UI). The user explicitly requested one complete Spec 5 delivery so the API and visual console land and verify end-to-end together.

### 2. Frontend stack: `Vite + React + TypeScript + Tailwind CSS + shadcn/ui + TanStack Query + pnpm`
- **Decision**: Use `Vite + React + React Router` (pure SPA) instead of `Next.js App Router` SSR.
- **Rationale**: Eliminates SSR hydration and Node runtime complexity for an internal governance workbench, accelerates local HMR and CI builds, keeps full React/TypeScript/Tailwind/shadcn/ui/TanStack Query ecosystem compatibility for future ECharts & workspace pages, and builds to pure static `web/dist/`. Update `docs/08-datapilot-project-structure-and-tech-stack.md` §3.2 to keep documentation aligned.
- **Alternative considered**: `Next.js App Router` (heavier SSR runtime not needed for governance console) or `Vue 3 + Naive UI` (diverges from planned React + shadcn/ui component model).

### 3. Auth seam: Lightweight Admin Token + `X-Actor` attribution in one dependency
- **Decision**: Implement `require_admin_auth` in `src/datapilot/api/deps.py`:
  - Uses `hmac.compare_digest` against `ApiSettings.admin_token` (`DATAPILOT_ADMIN_TOKEN`).
  - Fails closed (`503`) if `admin_token` is unset unless `DATAPILOT_DEV_ALLOW_ANONYMOUS=true`.
  - Mutating routes depend on `require_actor` reading `X-Actor` header (trimmed, non-empty, <= 64 chars) so every change leaves an accurate audit trail (`updated_by`, `published_by`, `proposed_by`, `reviewed_by`).
- **Rationale**: Protects sensitive datasource/publish endpoints immediately while keeping zero throwaway user/session tables; future Layer 7 SSO/RBAC replaces only `deps.py`.
- **Alternative considered**: Local `users`/`sessions` tables now (unnecessary throwaway auth before SSO) or zero auth (unsafe on shared LAN).

### 4. Exploratory proposal staging via `semantic_proposals` (Alembic `0005`)
- **Decision**: Add `semantic_proposals` table in `src/datapilot/db/tables.py` with Alembic migration `0005_add_semantic_proposals.py` and `src/datapilot/semantic/proposal_store.py`.
  - Columns: `id`, `domain_code`, `proposal_type` (`metric|join|rule|verified_query`), `title`, `payload` (`JSONB`), `source_sql`, `rationale`, `status` (`pending|approved|rejected`), `proposed_by`, `reviewed_by`, `review_note`, `applied_asset_key`, `created_at`, `reviewed_at`.
  - Approval validates the final payload against the corresponding Pydantic asset schema (`SingleMetricAsset` / `CrossTableMetricAsset` / `JoinAsset` / `RuleAsset` / `VerifiedQueryAsset`), auto-generates `code` if blank, upserts into `semantic_assets` via `SemanticAssetStore`, and atomically marks the proposal `approved` (conditional `WHERE status = 'pending'` update prevents double-approval races → `409 Conflict`).
- **Rationale**: Strictly separates unreviewed exploratory suggestions from curated `semantic_assets` and disabled legacy assets, preserves `source_sql` and review rationale, and is directly reusable by Layer 6 `evolution/`.
- **Alternative considered**: Storing drafts as `disabled` rows in `semantic_assets` (pollutes disabled assets and drops review metadata).

### 5. Optional background patrol scheduler with PostgreSQL advisory locks
- **Decision**: Implement `src/datapilot/api/scheduler.py` started inside FastAPI `lifespan` only when `DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES > 0` (default `0` = off). Each tick opens a PG connection, attempts `SELECT pg_try_advisory_lock(:lock_id)` using a fixed 64-bit integer key, runs `patrol_schema_drift()` and `refresh_watermarks()` if acquired, logs outcomes/errors without crashing, and releases the lock in `finally`.
- **Rationale**: Zero external broker/scheduler dependencies (no Celery/Redis/APScheduler), multi-worker safe, and completely silent during offline tests.
- **Alternative considered**: External cron only (less convenient for single-container deployment) or `APScheduler` (unnecessary extra dependency).

### 6. Thin API routing, auto-code generation, and Playground safety
- **Decision**:
  - Group routes under `/api/v1/semantic/` across 5 focused modules (`datasources.py`, `assets.py`, `releases.py`, `proposals.py`, `playground.py`) plus `/api/v1/health`.
  - Auto-generate `CodeStr` identifiers (`<prefix>_<8-hex>`, e.g. `metric_a1b2c3d4`) when UI omits `code` for domain/metric/rule/verified_query creation, while still accepting manual readable codes (e.g. `ad_spend`).
  - Playground `check-sql` and `run-sql` build `GuardrailContext` strictly from the domain's active release package via `SemanticRetriever` / `GuardrailContext.from_release_package`, enforce `SafeQueryExecutor` (read-only AST + RLS + partition pruning + additivity + join safety + `EXPLAIN` cost check + Gate 3 masking/translation), cap `max_rows` at `1..500` (default `100`), and NEVER execute raw SQL directly on adapters.
  - Note on `SemanticAssetStore` / `WarehouseSyncStore` reuse: add at most tiny read helpers only if strictly needed (e.g., `list_domain_summaries` or counting open drift issues by domain in a single SQL query) rather than N+1 loops in API routes.

### 7. Frontend architecture & visual clarity (6 wizard pages)
- **Decision**:
  - Use a clean, focused enterprise data-tool visual language: persistent top bar (brand, active domain selector with `vN` badge, `X-Actor` input/badge, open drift count pill, auth token lock button) + 6-step horizontal/sidebar wizard navigation corresponding directly to `docs/10` §3.1.
  - Use `TanStack Query` for server-state caching and invalidation; keep a single typed API client (`web/src/lib/api.ts`) injecting `Authorization` (from `sessionStorage`) and `X-Actor` (from `localStorage`) and normalizing backend Chinese error responses.
  - Keep component count disciplined: small reusable shadcn/ui primitives (`Button`, `Card`, `Badge`, `Dialog`, `Tabs`, `Input`, `Select`, `Table`, `Toast/Alert`) plus one cohesive page module per wizard step (`DomainsPage`, `TablesPage`, `JoinsPage`, `MetricsPage`, `RulesPage`, `PublishPage` with 4 sub-tabs).

### 8. CI and `scripts/verify.py` frontend integration
- **Decision**:
  - Add `.gitignore` rules for `web/node_modules/`, `web/dist/`, `web/.next/`, `web/next-env.d.ts`, `web/tsconfig.tsbuildinfo`.
  - Add `web-quality` job in `.github/workflows/ci.yml` (`actions/setup-node` Node 22 + `pnpm/action-setup` + `pnpm install --frozen-lockfile` + `pnpm typecheck` + `pnpm build`).
  - Extend `scripts/verify.py` to detect changed paths starting with `web/` (when `web/package.json` exists) and append `web typecheck` (`pnpm --dir web typecheck`) and `web build` (`pnpm --dir web build`) to the executed checks and Markdown evidence card.

## Risks / Trade-offs

- **[Risk] Large combined PR churn (backend + new frontend workspace)** → **Mitigation**: Keep `api/` thin with zero duplicated business logic, keep `web/src/` concise with reusable primitives, and structure `tasks.md` into clean verifiable milestones; lockfiles (`uv.lock`, `pnpm-lock.yaml`) are already excluded from size-warning counts in `.github/risk-rules.json`.
- **[Risk] `test_architecture_boundaries.py` or `mypy` regressions when adding FastAPI/web** → **Mitigation**: Keep `api/` outside `core/` and `agent/`; keep all FastAPI route handlers strictly typed (`disallow_untyped_defs = true`); avoid `eval`/`new Function`/`dangerouslySetInnerHTML` anywhere in `web/src/`.
- **[Risk] Concurrent approval of the same proposal causing duplicate writes** → **Mitigation**: Execute approval transition with an atomic conditional update (`WHERE id = :id AND status = 'pending'`) inside one DB transaction before/with asset upsert, returning `409 Conflict` on race loss.
- **[Risk] Untracked legacy `web/.next` and `web/node_modules` colliding with fresh Vite setup** → **Mitigation**: Clean stale untracked Next.js files under `web/` before running `pnpm install` and lock `.gitignore` so build artifacts never leak into `git status`.
- **[Risk] Playground `run-sql` abused to bypass RLS or pull huge datasets** → **Mitigation**: Require admin auth token, enforce `SafeQueryExecutor` on every call (Fail-Closed RLS unless admin explicitly checks `rls_bypass` for debugging), and hard-cap `max_rows <= 500`.
- **[Risk] Windows PowerShell 5.1 subprocess resolution for `pnpm` in `scripts/verify.py`** → **Mitigation**: Resolve `shutil.which("pnpm")` (finding `pnpm.cmd` on Windows) so `subprocess.run` works identically on Windows and Linux CI without `shell=True`.

## Migration Plan

1. Run `alembic upgrade head` (applies revision `0005_add_semantic_proposals.py`, purely additive table creation with zero impact on existing tables; `alembic downgrade -1` cleanly drops `semantic_proposals`).
2. Install updated Python dependencies (`uv sync --locked`) and frontend dependencies (`pnpm --dir web install --frozen-lockfile`).
3. Configure `.env` / environment variables (`DATAPILOT_DATABASE_URL`, `DATAPILOT_SECRET_KEYS`, `DATAPILOT_ADMIN_TOKEN` or `DATAPILOT_DEV_ALLOW_ANONYMOUS=true`, optional `DATAPILOT_DRIFT_PATROL_INTERVAL_MINUTES`).
4. Start backend (`uv run uvicorn datapilot.api.app:create_app --factory --host 127.0.0.1 --port 8000`) and frontend dev server (`pnpm --dir web dev`, proxying `/api` to port `8000`).
5. Rollback safety: If any API issue arises, CLI (`python -m datapilot.semantic.cli`) remains untouched and 100% functional; downgrading Alembic `0005` drops only `semantic_proposals`.

## Open Questions

- None blocking; all 7 key scope, tech-stack, auth, proposal-inbox, scheduler, playground, and CI decisions were explicitly confirmed during `/opsx-explore /grill-me`.
