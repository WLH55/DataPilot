## 1. Database Schema & Migration (`0003_governance_departments_and_llm_config`)

- [x] 1.1 Add `departments`, `department_members`, `department_invitations`, `department_table_grants`, and `llm_model_configs` table definitions plus nullable `roles.dept_id` column in `src/datapilot/db/tables.py`.
- [x] 1.2 Create Alembic migration `src/datapilot/db/migrations/versions/0003_governance_departments_and_llm_config.py` with full `upgrade()` (including backfill of existing non-empty `users.dept_id` into `departments` and `department_members`) and clean `downgrade()`.
- [x] 1.3 Add encrypted `LlmConfigRepository` in `src/datapilot/db/llm_configs.py` supporting `default` + 4-role (`reasoning`/`fast`/`embed`/`judge`) upsert, secret preservation on omitted key, PG-over-`.env` effective `LlmSettings` resolution, and redacted response summaries.

## 2. Cold-Start Setup, Self-Registration & Two-Tier Department Governance

- [x] 2.1 Implement atomic zero-user cold-start setup (`GET /api/v1/auth/setup-status`, `POST /api/v1/auth/setup`) using PostgreSQL transaction advisory lock (`pg_advisory_xact_lock`) so only the first user becomes active super-admin and subsequent calls return HTTP 409 `SETUP_ALREADY_COMPLETED`.
- [x] 2.2 Simplify `POST /api/v1/auth/register` to accept email, display name, password, and optional `invite_code`, activating accounts immediately with zero roles/grants (Fail-Closed), issuing an `HttpOnly` session cookie, and atomically joining the invited department when `invite_code` is valid; enrich `GET /api/v1/auth/me` with `departments` and `managed_departments`.
- [x] 2.3 Extend `src/datapilot/api/rbac.py` and `src/datapilot/api/store.py` so `resolve_user_context` enforces Fail-Closed intersection between department-scoped roles (`roles.dept_id`) and `department_table_grants` (preserving strict PII union and existing platform-role compatibility).
- [x] 2.4 Implement `src/datapilot/api/routes_departments.py` covering self-service department creation, listing my departments, active department switching, expiring/capped invite link generation/revocation, join-by-code, member management, and department-admin scoped role & user-RLS CRUD strictly validated against `department_table_grants`.
- [x] 2.5 Expand `src/datapilot/api/routes_admin.py` with full super-admin user CRUD (create user, password reset revoking active sessions, status toggle, admin toggle with self-demotion guard), full RBAC role & `role_table_grants` CRUD (`POST/PUT/DELETE /api/v1/admin/roles`), and department table ceiling management (`GET/PUT /api/v1/admin/departments/{dept_id}/table-grants`).

## 3. Live Datasources, Unified 4-Role Models & Runtime Hot Reload

- [x] 3.1 Add `LlmRouter.reload_settings()` in `src/datapilot/llm/router.py` (atomic settings swap + graceful old client cleanup) and `RuntimeReloader` in `src/datapilot/api/runtime_reload.py` for synchronized hot reload of `ToolRuntimeDeps.adapters` and `LlmRouter` without server restart.
- [x] 3.2 Implement `src/datapilot/api/routes_datasources.py` (`GET/POST/PUT/DELETE /api/v1/admin/datasources`, `POST /test`, `POST /{id}/test`) with Fernet credential encryption, password preservation on edit, read-only connectivity probe (`SELECT 1` + table count), redacted errors, and automatic adapter hot-reload.
- [x] 3.3 Implement `src/datapilot/api/routes_models.py` (`GET/PUT /api/v1/admin/models`, `POST /api/v1/admin/models/test`) loading/saving `llm_model_configs` with PG-over-`.env` fallback, live chat/embed probe, runtime `LlmRouter` hot-reload, and `embed_rebuild_recommended` detection when the `embed` model changes; wire PG model config loading into `create_app` lifespan startup.

## 4. Semantic Asset Governance, YAML Dry-Run Import/Export & Embedding Indexer

- [x] 4.1 Extend `src/datapilot/semantic/store.py` with full CRUD helpers for tables/columns, metrics, terms, rules, fewshots, and value anchors, idempotent few-shot upsert by `(question, dialect)` when `id` is omitted, datasource-name & optional top-level `domain` normalization for YAML/JSON `SemanticBundle` dry-run/commit import, and delta-hashed `rebuild_embeddings(embedder, batch_size=32)`.
- [x] 4.2 Implement `src/datapilot/api/routes_semantic.py` exposing one-click `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft` (running `SemanticDrafter`), full 6-entity CRUD & certification endpoints, `POST /api/v1/admin/semantic/import` (`dry_run` preview + commit), `GET /api/v1/admin/semantic/export` (YAML/JSON download with optional datasource/domain filter), and `POST /api/v1/admin/semantic/embeddings/rebuild`.

## 5. Frontend Setup Wizard, Department Switcher & Modular Governance Console

- [x] 5.1 Add `web/src/app/setup/page.tsx` cold-start super-admin wizard and wire `setup-status` guard on `/`, `/login`, and `/register`; simplify `web/src/app/register/page.tsx` to email, display name, password, and optional `?invite=` code prefill, landing directly in the workbench with a zero-grant onboarding card when unassigned.
- [x] 5.2 Add `web/src/components/DepartmentSwitcherModal.tsx` to the workbench top bar for switching active departments, self-creating a department, joining via invite code, and navigating to `/admin` for both super-admins and department admins.
- [x] 5.3 Refactor `web/src/components/AdminConsole.tsx` into modular components under `web/src/components/admin/` (`AdminShell.tsx`, `DatasourcesPanel.tsx`, `ModelsPanel.tsx`, `SemanticCatalogPanel.tsx`, `DepartmentsPanel.tsx`, `UsersRolesPanel.tsx`, `AuditPanel.tsx`) and expand `web/src/lib/api.ts` + `web/src/lib/types.ts` for all new endpoints, respecting super-admin vs. department-admin visibility.
- [x] 5.4 Implement the 6-tab visual editor (`表与列`, `认证指标`, `业务术语`, `业务规则`, `问答样例`, `值锚点`), table/metric certification controls, YAML/JSON upload + dry-run preview modal + download export, and one-click embedding rebuild progress/feedback in `SemanticCatalogPanel.tsx`.

## 6. Verification, Security Tests & Quality Gates

- [x] 6.1 Add L1 unit tests covering atomic `/setup` concurrency/locking, invite-code expiry/cap/revocation, department table ceiling anti-escalation red-team cases, encrypted `LlmConfigRepository` + `LlmRouter.reload_settings()`, datasource hot-reload + password redaction, and YAML dry-run/idempotent import + delta embedding rebuild.
- [x] 6.2 Add L2 integration tests (`tests/integration/test_governance_console_e2e.py`) against live PostgreSQL 17 verifying migration `0003`, `/setup` -> `/register` -> department create/invite -> ceiling-enforced RBAC/RLS -> datasource CRUD & `SemanticDrafter` -> YAML import -> model config hot-reload with zero residual test rows.
- [x] 6.3 Add Vitest unit/component tests in `web/src/` covering `/setup`, simplified `/register`, department switcher, and admin CRUD panels; pass all backend gates (`uv sync --locked`, `ruff check`, `ruff format --check`, `mypy`, `pytest -m "not eval and not integration" --cov`) and frontend gates (`pnpm --dir web typecheck`, `lint`, `test`, `build`) plus independent read-only OCR review.
