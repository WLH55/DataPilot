## Why

Steps 1–3 delivered DataPilot's offline-verified SQL guardrails & Parquet/DuckDB execution (`data/`), PG 17 semantic/LLM/memory/audit foundation (`db/`, `semantic/`, `llm/`, `memory/`, `observability/`), and LangGraph orchestrator (`agent/`). However, business users and analysts still have no authenticated web interface to register, get approved with row-level permissions, ask Fast/Deep questions with transparent SQL evidence, switch charts at 0ms, trace numbers back to data, revisit saved reports after Parquet expiry, or administer permissions and compliance audits.

Step 4 (`api-and-web-workbench`) completes the end-to-end MVP by building Layer 7: the FastAPI REST/SSE backend (`src/datapilot/api/`), PG 17 authentication/RBAC/RLS and session/report persistence (`0002_auth_rbac_and_workbench`), and the decoupled Next.js + Apache ECharts interactive analysis workbench (`web/`).

## What Changes

- **Database Schema (`src/datapilot/db/`)**:
  - Extend `src/datapilot/db/tables.py` and add Alembic migration `0002_auth_rbac_and_workbench` with 8 SQLAlchemy 2.0 Core tables: `users`, `user_sessions`, `roles`, `role_table_grants`, `user_roles`, `user_rls_scopes`, `chat_sessions`, and `chat_turns`.
- **Backend Authentication, RBAC/RLS & Workbench API (`src/datapilot/api/`)**:
  - Add FastAPI + Uvicorn + `sse-starlette` (+ `httpx` dev dependency) to `pyproject.toml` and lock with `uv.lock`.
  - Implement self-registration (`pending_approval`, zero grants, `Fail-Closed`), `hashlib.scrypt` password hashing, `HttpOnly` + `SameSite=Lax` PG opaque session cookies (zero JWT, zero redundant `Bearer` path), CSRF protection (`Origin` + `X-Requested-With: DataPilot` on mutating endpoints), and an `AuthProvider` protocol for future SSO integration.
  - Implement role-based table/column/PII policies combined with user-level RLS scopes (`user_rls_scopes`), computing a fresh `UserContext` per request with fail-closed table dropping when required RLS scopes are missing.
  - Implement SSE streaming endpoints (`/api/v1/chat/stream`, `/api/v1/chat/resume/stream`) wrapping `AgentOrchestrator.run_stream` / `resume_stream`, auto-saving turns, grounded number provenance, pending HITL interrupt state, and bounded frozen chart data snapshots (up to 2,000 rows per object) so saved reports remain interactive after 24h Parquet TTL expiry.
  - Implement owner-scoped session history, saved reports, Parquet/snapshot object row reads, preference confirmation/deactivation/deletion, bootstrap admin / `dev`-only demo seeding, and admin-only endpoints for user approval, role/RLS assignment, and read-only inspection of `sql_audit_logs`, `audit_traces`, `datasources`, and `semantic_tables`.
- **Frontend Analysis Workbench (`web/`)**:
  - Scaffold a decoupled `Next.js` (App Router) + `React` + `TypeScript` + `Tailwind CSS` + `Apache ECharts` + `pnpm` application with a streaming same-origin proxy route (`app/api/[...path]/route.ts`) that forwards cookies and SSE chunks cleanly without buffering.
  - Build `/login`, `/register`, `/pending`, `/` (adaptive split canvas with collapsible History / My Reports sidebar, center chat + collapsible SQL transparency + inline Deep HITL outline / `ask_user` / preference cards, resizable/fullscreen right Interactive Report Canvas with pure-data anti-XSS 12-type ECharts renderer, 0ms `eligible_chart_types` switcher, clickable number provenance highlighting, sortable/searchable data table, PNG/CSV/Markdown export, and historical snapshot indicator), and `/admin` (3-tab approval/RLS, role policy, and read-only audit/asset console).
- **Out of Scope (Post-MVP)**:
  - IM bots (Feishu/DingTalk/WeCom), read-only FastMCP server, `run_python_sandbox` Docker container pool, `Explore` & `Parallel Worker` subagents, full online semantic/Skill CRUD admin editors, Evolution auto-proposals, and `evals/datasets/` overhaul.

## Capabilities

### New Capabilities
- `auth-and-rbac`: Self-registration with pending admin approval, `scrypt` password auth, `HttpOnly` PG opaque session cookies with CSRF protection, RBAC table/column/PII + user-level RLS scope fail-closed resolution, bootstrap/dev seeding, and admin approval & read-only audit/asset APIs.
- `workbench-api-and-streaming`: FastAPI app factory, SSE chat & HITL resume streaming, automatic PG persistence of sessions/reports/provenance/frozen chart snapshots, owner-checked Parquet-with-snapshot-fallback object reads, and preference management APIs.
- `web-analysis-workbench`: Next.js + React + TypeScript + Tailwind CSS + Apache ECharts professional light-theme adaptive split workbench with same-origin SSE proxy, 12-chart pure-data anti-XSS renderer, 0ms legal chart switching, clickable number provenance, exports, history/report library, and admin console.

### Modified Capabilities

## Impact

- **Affected Backend Modules**: `pyproject.toml`, `uv.lock`, `src/datapilot/db/tables.py`, `src/datapilot/db/migrations/versions/0002_auth_rbac_and_workbench.py`, new package `src/datapilot/api/` (`__init__.py`, `config.py`, `auth.py`, `rbac.py`, `store.py`, `bootstrap.py`, `deps.py`, `routes_auth.py`, `routes_chat.py`, `routes_workbench.py`, `routes_admin.py`, `app.py`), optional `scripts/seed_workbench.py`.
- **Architecture Boundaries Preserved**: `core/` stays zero external deps; `agent/` never imports `fastapi`/`datapilot.db`/`sqlalchemy`; `data/guardrails/` stays engine-agnostic; PG strictly uses SQLAlchemy 2.0 Core + `psycopg3` (no `sqlalchemy.orm`, no `asyncpg`).
- **New Frontend Workspace**: `web/` (Next.js App Router + pnpm + Vitest unit tests + Playwright/browser visual verification).
- **Testing & Verification**: Offline backend unit tests (`tests/unit/test_api_*.py`), live PG 17 + MySQL + Doris API integration tests (`tests/integration/test_api_e2e.py`), frontend typecheck/lint/build/Vitest, and independent read-only OCR review.
