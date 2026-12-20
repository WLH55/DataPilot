## Context

DataPilot's MVP (Steps 1–4) established the core contracts (`core/`), 5-gate AST SQL guardrails & Parquet/DuckDB execution (`data/`), PostgreSQL 17 persistence & hybrid semantic catalog (`db/`, `semantic/`, `llm/`, `memory/`, `observability/`), LangGraph orchestrator (`agent/`), and initial FastAPI + Next.js workbench (`api/`, `web/`).

However, operational governance currently depends on `.env` files, CLI scripts, or raw SQL:
- There is no browser flow for zero-user cold-start admin setup (`/setup`).
- Registration forces a free-text department + approval wait (`/pending`) rather than letting users self-create departments and invite colleagues.
- `/admin` is mostly read-only: role policies, datasources, and semantic tables cannot be created or edited in the UI, and LLM/Embedding endpoints cannot be managed from the console at all.

Constraints from `AGENTS.md` and ADRs:
- Strictly SQLAlchemy 2.0 Core + `psycopg3` (no ORM, no `asyncpg`).
- `CredentialCipher` (Fernet) encrypts all datasource passwords and LLM API keys at rest; zero plaintext secrets in API responses, logs, or source code.
- `core/` remains zero external dependencies; `agent/` never imports `db`/`psycopg`/`sqlalchemy`/`fastapi`.
- Fail-Closed RBAC/RLS: adding departments or self-registration must NEVER let a non-super-admin escalate table, column, PII, or row access.

## Goals / Non-Goals

**Goals:**
- Provide a zero-friction, secure cold-start `/setup` flow for empty databases while keeping `.env` bootstrap compatible.
- Implement two-tier department governance: self-service department creation + invite links/codes + active department switching, paired with platform-assigned department table ceilings (`department_table_grants`) so department admins manage their own team strictly inside safe boundaries.
- Deliver full CRUD APIs and responsive light-theme UI modules for Datasources (with adapter hot-reload), 4-Role Models (with `LlmRouter` hot-reload), Semantic Assets (one-click `SemanticDrafter` + 6-tab visual authoring + dry-run YAML/JSON import/export + embedding batch rebuild), Departments & Invitations, and Users/Roles/RLS bindings.

**Non-Goals:**
- Multi-tenant database isolation (separate PG schemas or per-department warehouse credentials); all departments share platform-managed datasources and semantic catalog, governed via `department_table_grants` and RBAC/RLS.
- External OAuth2/OIDC/LDAP/DingTalk SSO providers (keeping `AuthProvider` extensible for a future change).
- Automated evaluation dataset authoring or `tianji_bi` test warehouse seeding (handled cleanly in sibling change `tianji-evals-and-semantic-pack`).

## Decisions

### 1. Atomic Zero-User Cold-Start Setup (`/setup`)
- **Choice**: `GET /api/v1/auth/setup-status` checks `SELECT 1 FROM users LIMIT 1`. `POST /api/v1/auth/setup` opens a single PostgreSQL transaction, acquires `SELECT pg_advisory_xact_lock(<fixed_int64_key>)`, re-checks `COUNT(*) == 0`, inserts the first user with `is_admin=true, status="active"`, binds `admin_analyst`, optionally creates an initial department with `member_role="owner"`, and sets the `HttpOnly` `dp_session` cookie.
- **Alternative Considered**: Allowing self-promotion of an existing user or relying exclusively on `.env`. Rejected because self-promotion is a critical privilege-escalation flaw and `.env`-only setup blocks browser-first deployments.

### 2. Two-Tier Department Governance & Fail-Closed Ceiling Intersection
- **Choice**: Add four PG tables in migration `0003_governance_departments_and_llm_config` plus nullable `roles.dept_id` (`NULL` = platform-global role, non-null = department-scoped role):
  - `departments(id, dept_key UNIQUE, display_name, description, created_by, created_at, updated_at)`
  - `department_members(dept_id, user_id, member_role ['owner'|'admin'|'member'], joined_at, PRIMARY KEY (dept_id, user_id))`
  - `department_invitations(id, dept_id, code_hash UNIQUE, code_prefix, created_by, max_uses, used_count, expires_at, revoked_at, created_at)` — note: invite codes stored as random URL-safe tokens (or plaintext opaque code if admin needs to re-copy the invite link; since invite links are meant to be re-shared by department admins until revoked/expired, store `code` directly with unique index and enforce expiry + `max_uses` + revocation).
  - `department_table_grants(id, dept_id, table_fqn, allowed_columns JSONB, pii_columns JSONB, allow_all_columns BOOLEAN, created_at, updated_at, UNIQUE (dept_id, table_fqn))`
- **Permission Resolution Algorithm (`resolve_user_context`)**:
  1. Platform super-admin (`is_admin=true`) or platform-global role (`role.dept_id IS NULL`): resolves identically to existing Step 4 RBAC + RLS semantics (backward compatible with all 570 existing tests).
  2. Department-scoped role (`role.dept_id IS NOT NULL`):
     - Only evaluated when `role.dept_id == user.dept_id` (active department).
     - Intersected against `department_table_grants` for `role.dept_id`: if a table is absent from `department_table_grants`, it is dropped Fail-Closed; `allowed_columns` is intersected with the ceiling's `allowed_columns` (unless `allow_all_columns=true` on ceiling); `pii_columns` is the union of role PII and ceiling PII (never weakens PII protection).
  3. Write-time validation also rejects any department-admin role save attempting to reference a table or column outside `department_table_grants`.
- **Alternative Considered**: Letting department admins create datasources or bypass table ceilings. Rejected because enterprise warehouses hold cross-department PII and financial data; Fail-Closed ceilings guarantee zero privilege escalation.

### 3. Runtime Hot-Reload for Datasources & 4-Role LLM Configs
- **Choice**:
  - **Datasources**: Keep `ToolRuntimeDeps.adapters` as a mutable `dict[str, WarehouseAdapter]` shared with `WorkbenchRuntime` and guarded by an `asyncio.Lock` inside a small `RuntimeReloader` helper in `src/datapilot/api/runtime_reload.py`. On datasource create/update/delete, rebuild the `DorisAdapter` or `MySQLAdapter` from `DatasourceRepository`, atomically swap entries in `adapters`, and update `default_datasource_id` if needed.
  - **Models**: Add PG table `llm_model_configs(role_key PRIMARY KEY ['default'|'reasoning'|'fast'|'embed'|'judge'], enabled BOOLEAN, base_url TEXT, encrypted_api_key TEXT, model TEXT, timeout_sec FLOAT, max_retries INT, updated_by TEXT, updated_at TIMESTAMPTZ)`.
    - Add a clean `LlmRouter.reload_settings(new_settings: LlmSettings)` coroutine that swaps `self._settings` and gracefully closes stale cached `AsyncOpenAI` clients under an internal lock.
    - Effective `LlmSettings` merges: PG role override -> PG `default` -> env `LlmSettings` role override -> env `LlmSettings` default. `EMBED` remains strictly opt-in (`enabled=true` and non-empty `model`).
    - When `DATAPILOT_SECRET_KEYS` is missing on startup, write endpoints for datasources and model API keys return an actionable HTTP 400 `SECRET_KEY_NOT_CONFIGURED` rather than silently storing plaintext.
- **Alternative Considered**: Writing `.env` from the web process or requiring container restarts. Rejected because `.env` mutation is unsafe in containers/multi-replica deployments and ruins UX.

### 4. Reusing `SemanticBundle` for Frontend YAML/JSON Import, Dry-Run, and Embedding Rebuild
- **Choice**: Reuse `SemanticBundle` and `SemanticStore.import_bundle()` / `export_bundle()` directly instead of inventing a second YAML format:
  - Accept optional top-level convenience fields in uploaded YAML (`datasource: "<datasource_name>"` and `domain: "<tag>"`) and normalize them into concrete `TableCatalogEntry.datasource_id` and `metadata_json["domain"]` / `metric.domain` / `term.domain` before validating via `SemanticBundle.model_validate()`.
  - Add idempotent lookup for `fewshots` by `(question, dialect)` when `shot.id` is omitted so re-importing the same YAML never duplicates few-shots.
  - Add `SemanticStore.rebuild_embeddings(embedder, batch_size=32)`: builds deterministic source texts for all active tables, columns, terms, metrics, and few-shots, computes SHA-256 `content_hash`, skips rows whose `(collection, asset_id, model_name, content_hash)` already matches in `semantic_embeddings`, embeds only deltas in batches, and returns `{model_name, dimensions, indexed, skipped, total}`.
  - `domain` on tables is stored cleanly in `semantic_tables.metadata_json["domain"]` (optional string, zero schema bloat, zero hardcoded cross-domain query blocking).

### 5. Modular Frontend Architecture (`/admin` & Workbench Header)
- **Choice**: Refactor the monolithic 1,852-line `AdminConsole.tsx` into focused domain panels under `web/src/components/admin/` (`AdminShell.tsx`, `DatasourcesPanel.tsx`, `ModelsPanel.tsx`, `SemanticCatalogPanel.tsx`, `DepartmentsPanel.tsx`, `UsersRolesPanel.tsx`, `AuditPanel.tsx`) plus `DepartmentSwitcherModal.tsx` in the workbench header and `/setup/page.tsx`.
- **Role-Aware Navigation**:
  - Platform super-admin (`is_admin=true`): sees all 6 sidebar modules in `/admin`.
  - Department admin (`managed_departments.length > 0`, `is_admin=false`): sees `部门与邀请` and `部门成员与角色` scoped strictly to their managed departments; backend enforces identical authorization on `/api/v1/departments/*` vs `/api/v1/admin/*`.

## Risks / Trade-offs

- **[Risk] Changing `/register` from `pending_approval` to immediate `active` (zero-grant) changes existing Step 4 registration test expectations** → Mitigation: Update Step 4 auth specs (`MODIFIED Requirements`) and auth tests explicitly; keep `pending_approval` status handling intact for any legacy pending rows and guarantee newly registered users have strictly zero table grants (Fail-Closed).
- **[Risk] Hot-reloading `LlmRouter` or `adapters` while an SSE stream is mid-turn** → Mitigation: Only replace dict references and schedule old client close after reference swap; existing in-flight coroutines keep their local client/adapter reference until completion.
- **[Risk] Large YAML semantic bundle upload or slow Embedding API call blocking request workers** → Mitigation: Enforce max upload payload size (2 MB), validate via `yaml.safe_load`, batch embeddings (32 texts per call) with bounded timeout, and report per-collection progress/counts cleanly.
- **[Risk] Department admin privilege escalation through crafted table/column payloads** → Mitigation: Enforce department ceiling check both on write (403 `DEPARTMENT_CEILING_EXCEEDED`) and on read (`resolve_user_context` runtime intersection), covered by dedicated red-team unit tests.

## Migration Plan

1. Add Alembic migration `0003_governance_departments_and_llm_config` creating `departments`, `department_members`, `department_invitations`, `department_table_grants`, `llm_model_configs`, and nullable `roles.dept_id` (plus indexes and unique constraints).
2. Backfill existing non-empty `users.dept_id` values during migration (or startup helper) into `departments` + `department_members` so existing seeded accounts (`growth_us`, `growth_eu`) continue working seamlessly without data loss.
3. Rollback: `alembic downgrade -1` cleanly drops the 5 new tables and `roles.dept_id` without touching existing Step 1–4 tables.
