## 1. Dependencies & PostgreSQL 17 Schema (`setup-4`)

- [x] 1.1 Add runtime dependencies (`fastapi>=0.115.0`, `uvicorn[standard]>=0.34.0`, `sse-starlette>=2.2.0`) and dev dependency (`httpx>=0.28.0`) to `pyproject.toml`, run `uv lock` and `uv sync --locked`.
- [x] 1.2 Add the 8 SQLAlchemy 2.0 Core tables (`users`, `user_sessions`, `roles`, `role_table_grants`, `user_roles`, `user_rls_scopes`, `chat_sessions`, `chat_turns`) to `src/datapilot/db/tables.py` and export them from `src/datapilot/db/__init__.py`.
- [x] 1.3 Create Alembic migration `src/datapilot/db/migrations/versions/0002_auth_rbac_and_workbench.py` (`down_revision = "0001_initial_foundation"`), add schema unit tests in `tests/unit/test_db_auth_workbench_schema.py`, and verify `alembic upgrade head` against local `datapilot-postgres`.

## 2. Backend Auth, RBAC/RLS, Workbench Store & Bootstrap (`auth-4`)

- [x] 2.1 Implement `src/datapilot/api/config.py` (`ApiSettings` reading env-only cookie/CSRF/origin/session-TTL/bootstrap-admin settings without hardcoded secrets) and `src/datapilot/api/auth.py` (`hash_password`/`verify_password` via stdlib `hashlib.scrypt`, `AuthProvider` protocol + `LocalPasswordAuthProvider`, opaque token generation & SHA-256 hashing, cookie helpers, and double-lock CSRF validation).
- [x] 2.2 Implement `src/datapilot/api/rbac.py` (`resolve_user_context` merging multi-role table/column/PII grants with user-level `user_rls_scopes`, enforcing strict `Fail-Closed` table omission when required RLS columns lack values and preserving strict PII unions).
- [x] 2.3 Implement `src/datapilot/api/store.py` (async SQLAlchemy 2.0 Core + in-memory fallback store for users, sessions, roles, grants, RLS scopes, `chat_sessions`, `chat_turns`, bounded `<= 2,000`-row frozen chart snapshot extraction, 0-Token number provenance extraction, owner-verified Parquet-to-snapshot fallback reader, and read-only admin audit/asset queries).
- [x] 2.4 Implement `src/datapilot/api/bootstrap.py` (env-driven initial admin + default role seeding and `dev`/`test`-only demo account seeding that raises `FailClosedError` in `staging`/`prod`) and `src/datapilot/api/deps.py` (FastAPI dependency providers for active user, pending-or-active user, admin user, CSRF guard, and live `UserContext` resolution).
- [x] 2.5 Write comprehensive offline unit tests in `tests/unit/test_api_auth_rbac.py` and `tests/unit/test_api_store.py`.

## 3. FastAPI Routes, SSE Streaming & App Wiring (`routes-4`)

- [x] 3.1 Implement `src/datapilot/api/routes_auth.py` (`POST /api/v1/auth/register`, `POST /api/v1/auth/login`, `POST /api/v1/auth/logout`, `GET /api/v1/auth/me`, plus `GET /api/v1/auth/demo-accounts` returning non-secret quick-fill hints only when `dev`/`test` demo mode is active).
- [x] 3.2 Implement `src/datapilot/api/routes_chat.py` (`POST /api/v1/chat/stream` and `POST /api/v1/chat/resume/stream` via `sse-starlette`, emitting `session_ready`, real-time `AgentEvent`s, persisting `chat_sessions`/`chat_turns`/snapshots/provenance/`pending_interrupt_json`, and emitting `turn_saved`).
- [x] 3.3 Implement `src/datapilot/api/routes_workbench.py` (owner-verified `GET /api/v1/sessions`, `GET /api/v1/sessions/{session_id}`, `DELETE /api/v1/sessions/{session_id}`, `GET /api/v1/reports`, `GET /api/v1/reports/{turn_id}`, `GET /api/v1/objects/{obj_id}/rows`, `GET /api/v1/preferences`, `POST /api/v1/preferences/{id}/confirm`, `POST /api/v1/preferences/{id}/deactivate`, `DELETE /api/v1/preferences/{id}`, and `GET /api/v1/catalog/summary`).
- [x] 3.4 Implement `src/datapilot/api/routes_admin.py` (admin-only user listing, `POST /api/v1/admin/users/{id}/approve`, `POST /api/v1/admin/users/{id}/reject`, `PATCH /api/v1/admin/users/{id}/permissions`, `PATCH /api/v1/admin/users/{id}/status`, `GET /api/v1/admin/roles`, and read-only `GET /api/v1/admin/audit/sql`, `GET /api/v1/admin/audit/traces`, `GET /api/v1/admin/assets/datasources`, `GET /api/v1/admin/assets/tables` with password fields strictly excluded).
- [x] 3.5 Implement `src/datapilot/api/app.py` (`create_app` factory with lifespan wiring PG engine, `AsyncPostgresSaver`, `AgentOrchestrator`, `GET /healthz`, and global error handlers), `src/datapilot/api/__init__.py`, and `scripts/seed_workbench.py`.
- [x] 3.6 Write offline FastAPI route & SSE unit tests (`tests/unit/test_api_routes.py`) and live PG 17 + MySQL + Doris integration E2E tests (`tests/integration/test_api_e2e.py`).

## 4. Next.js Core, Same-Origin Proxy & Pure-Data ECharts Engine (`web-core-4`)

- [x] 4.1 Scaffold `web/` with `Next.js` (App Router), `React`, `TypeScript` (strict), `Tailwind CSS`, `Apache ECharts`, `lucide-react`, `react-markdown`, `remark-gfm`, `Vitest`, and `pnpm` (`package.json`, `pnpm-lock.yaml`, `tsconfig.json`, `next.config.ts`, `vitest.config.ts`, `postcss.config.mjs`, `eslint.config.mjs`).
- [x] 4.2 Implement CSS design token theme (`web/src/app/globals.css`, `web/src/app/layout.tsx`) for the cool-white/slate professional light data workbench (`#F8FAFC` / `#FFFFFF` / `#0F766E` / `#D97706`, `tabular-nums`, future dark-mode CSS variable structure).
- [x] 4.3 Implement same-origin non-buffering streaming proxy route (`web/src/app/api/[...path]/route.ts`) preserving `Cookie`, `Set-Cookie`, `X-Requested-With`, `Origin`, and raw `ReadableStream` SSE chunks.
- [x] 4.4 Implement `web/src/lib/{types,api,echarts-builder,provenance,export}.ts` covering all 12 `ChartType` pure-data anti-XSS ECharts builders, Chinese disabled-chart reason explanations, clickable grounded-number provenance matcher, and PNG/UTF-8-BOM-CSV/Markdown export utilities.
- [x] 4.5 Write Vitest unit tests (`web/src/lib/__tests__/*.test.ts`) verifying all 12 chart types, `eligible_chart_types` rules, zero-XSS text escaping, provenance matching, CSV escaping, and SSE stream parsing.

## 5. Web Pages & Interactive Workbench Components (`web-ui-4`)

- [x] 5.1 Implement authentication pages (`/login`, `/register`, `/pending`) and `AuthShell.tsx` (registration form with department/reason, friendly pending-approval screen with logout, and `dev`-only quick-fill demo hints when advertised by backend).
- [x] 5.2 Implement `WorkbenchSidebar.tsx` (collapsible left rail with `历史对话` / `我的报告` dual tabs, new analysis button, active preferences toggle/delete drawer, current permissions/table scope popover, and admin entry link).
- [x] 5.3 Implement `ChatPane.tsx` (centered empty-state welcome with `Auto`/`Fast`/`Deep` selector, starter prompts & catalog overview, live SSE step timeline, collapsible SQL transparency pill showing raw SQL vs RLS-rewritten SQL, and inline Deep outline approval, `ask_user`, and preference proposal cards).
- [x] 5.4 Implement `ReportCanvas.tsx` (resizable slide-out right Interactive Report Canvas with fullscreen toggle, amber `Self-Judge` risk banner, clickable number provenance narrative, 0ms `eligible_chart_types` switcher bar with disabled tooltips, sortable/searchable Data Table tab, PNG/CSV/Markdown exports, and historical snapshot indicator) and wire `/` (`web/src/app/page.tsx`).
- [x] 5.5 Implement 3-tab `AdminConsole.tsx` and `/admin` (`web/src/app/admin/page.tsx`): Tab 1 user approval & role/RLS scope management, Tab 2 role table/column/PII policies, Tab 3 read-only SQL audit logs, audit traces/tokens, datasources, and semantic tables.
- [x] 5.6 Verify `pnpm typecheck`, `pnpm lint`, `pnpm test`, and `pnpm build` pass cleanly in `web/`.

## 6. Independent Verification, Live Browser Acceptance & Final Sign-Off (`verifier-4`)

- [x] 6.1 Run independent read-only OCR review (`ocr delegate preview` + `ocr delegate rule`) across all Step 4 backend and frontend changes and resolve all Critical/High/Medium findings.
- [x] 6.2 Verify all offline and live gates pass: `uv sync --locked`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, `uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing`, `uv run pytest -m integration -v`, `pnpm --dir web typecheck && lint && test && build`, and `openspec validate "api-and-web-workbench" --strict`.
- [x] 6.3 Boot FastAPI + Next.js locally and verify the end-to-end UI flow (register -> pending -> admin approve -> workbench login -> report/chart/0ms switch/admin tabs) with visual check before sign-off.
