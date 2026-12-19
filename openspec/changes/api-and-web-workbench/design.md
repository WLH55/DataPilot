## Context

Steps 1–3 established DataPilot's core layers:
- `core/`: Zero-dependency contracts (`UserContext`, `TableGrant`, `RowFilter`, `ChartSpec`, `ChartType`, `DataObjectMeta`, `eligible_chart_types`, `CredentialCipher`).
- `data/`: 5-gate `sqlglot[c]` AST guardrails, read-only Doris/MySQL adapters, Zstd `ParquetStore`, `:memory:` DuckDB, and 0-Token `verify_answer_numbers`.
- `db/`, `semantic/`, `llm/`, `memory/`, `observability/`: PostgreSQL 17 (SQLAlchemy 2.0 Core + `psycopg3`, 15 tables at migration `0001_initial_foundation`), hybrid retrieval, 4-role LLM router, lineage & explicit preference memory, and OTel + PG audit ledger.
- `agent/`: LangGraph `StateGraph` (`AgentOrchestrator.run_stream` / `resume_stream`), PG checkpointer (`AsyncPostgresSaver`), fixed 7 atomic tools, Fast/Deep routing, Deep grounded HITL outline `interrupt()`, and isolated `Self-Judge`.

Step 4 delivers Layer 7 (`src/datapilot/api/` + `web/`) while preserving every hard boundary enforced by `tests/unit/test_architecture_boundaries.py`:
- `core/` remains zero external dependencies.
- `agent/` never imports `fastapi`, `starlette`, `datapilot.db`, `psycopg`, or `sqlalchemy`.
- PG persistence strictly uses SQLAlchemy 2.0 Core + `psycopg3` (no `sqlalchemy.orm`, no `asyncpg`).
- Visualizations remain strictly pure-data `ChartSpec` JSON with zero executable JS from backend.

## Goals / Non-Goals

**Goals:**
- Complete self-registration (`pending_approval`, zero grants, `Fail-Closed`) with `hashlib.scrypt` password storage, `HttpOnly` + `SameSite=Lax` PG opaque session cookies, and CSRF validation (`Origin` + `X-Requested-With: DataPilot`).
- Decouple role-level table/column/PII policies from user-level RLS scopes (`user_rls_scopes`), dynamically computing a fresh `UserContext` per request so permission changes or account disabling take effect immediately.
- Stream `AgentOrchestrator` execution and HITL resume over SSE (`/api/v1/chat/stream`, `/api/v1/chat/resume/stream`) and auto-save sessions, reports, grounded number provenance, and bounded frozen chart snapshots (`<= 2,000` rows/object) so saved reports remain interactive after 24h Parquet TTL expiry.
- Deliver a decoupled, publication-grade light-theme Next.js + Apache ECharts adaptive split workbench (`web/`) with same-origin SSE streaming proxy, 12-type pure-data chart rendering, 0ms legal chart switching, clickable number provenance, PNG/CSV/Markdown exports, and a 3-tab admin console.

**Non-Goals:**
- IM bots (Feishu/DingTalk/WeCom), read-only FastMCP server, `Authorization: Bearer` token auth path (deferred to dedicated API Key/OAuth when MCP is built), Docker Python sandbox (`sandbox/`), `Explore`/`Parallel Worker` subagents, full online semantic/Skill editors, Evolution auto-proposals, and `evals/datasets/` overhaul.

## Decisions

### Decision 1: Cookie-Only Opaque Session Auth + Double-Lock CSRF (No JWT, No Redundant Bearer)
- **Choice**: Use `secrets.token_urlsafe(32)` opaque session tokens stored ONLY as SHA-256 hashes in PG `user_sessions`, delivered via `Set-Cookie: dp_session=<token>; HttpOnly; SameSite=Lax; Path=/` (`Secure` in `staging`/`prod`). Login response body never returns the raw token. All mutating requests (`POST`, `PUT`, `PATCH`, `DELETE`) verify `X-Requested-With: DataPilot` and, when present, verify same-origin `Origin`.
- **Rationale**: Prevents XSS token theft (`HttpOnly`), blocks CSRF (`SameSite=Lax` + custom header/Origin), enables instant revocation and live RBAC/RLS re-evaluation on every request (unlike stateless JWTs), and avoids building speculative Bearer code paths before MCP exists.
- **Extensibility**: Define a thin `AuthProvider` protocol (`authenticate(email, password)`) with `LocalPasswordAuthProvider` so future enterprise SSO/OIDC providers plug in without modifying session or RBAC resolution.

### Decision 2: RBAC (Table/Column/PII) + User-Level RLS Scope Separation with Fail-Closed Merging
- **Choice**: Add 6 auth/RBAC tables (`users`, `user_sessions`, `roles`, `role_table_grants`, `user_roles`, `user_rls_scopes`) in Alembic revision `0002_auth_rbac_and_workbench`.
- **Resolution Algorithm (`resolve_user_context`)**:
  1. Non-`active` users (`pending_approval`, `rejected`, `disabled`) or users with no roles receive empty `table_grants={}` and are blocked (`403 ACCOUNT_NOT_ACTIVE`) before reaching any workbench endpoint.
  2. For each granted `table_fqn` across a user's roles:
     - `allowed_columns` = union across grants;
     - `pii_columns` = union across grants (adding a role never weakens PII protection);
     - `allow_all_rows` = `True` if any matching role grant or matching `user_rls_scopes` row sets `allow_all_rows=True`.
  3. If `not allow_all_rows`:
     - Collect all `required_rls_columns` declared by role grants for that table.
     - Resolve each required column from user-specific table scope (`table_fqn == tbl`), falling back to wildcard user scope (`table_fqn == "*"`), or role `fixed_row_filters`.
     - **Fail-Closed Rule**: If ANY required RLS column has no non-empty `RowFilter`, omit that table from `UserContext.table_grants` entirely (never fall back to unrestricted full-table access).
     - Also attach any additional non-conflicting user scopes targeting columns present in `allowed_columns`.

### Decision 3: Auto-Saved Sessions, Reports, Provenance & Bounded Chart Snapshots
- **Choice**: Add `chat_sessions` and `chat_turns` in migration `0002`.
- **Snapshot Strategy**: When a turn completes with charts or active `DataObjectMeta`, persist up to `2,000` rows per referenced `obj_id` into `chat_turns.chart_snapshots_json` along with `total_rows`, `truncated`, `columns`, and `captured_at`.
- **Read-Path Fallback (`GET /api/v1/objects/{obj_id}/rows`)**:
  1. Verify strict ownership (`data_objects.user_id == current_user.user_id` or owning `chat_turns.user_id == current_user.user_id`) to prevent IDOR.
  2. If the live Parquet record is active, unexpired (`expires_at > now`), and present on disk, serve paginated rows from `ParquetStore` (`is_snapshot: false`).
  3. Otherwise transparently fall back to the saved `chart_snapshots_json[obj_id]` (`is_snapshot: true`, `snapshot_created_at: ...`) so historical reports remain interactive and switchable indefinitely without broken charts.
- **Provenance Persistence**: Compute 0-Token `NumberEvidence` matches against active turn datasets (`verify_answer_numbers`) and store compact citations (`[{token, value, source, obj_id, column}]`) in `chat_turns.provenance_json` so the frontend renders clickable grounded-number highlights.

### Decision 4: Decoupled Next.js App Router + Streaming Same-Origin Proxy
- **Choice**: Implement `web/` with `Next.js` (App Router), `React`, `TypeScript`, `Tailwind CSS`, `Apache ECharts`, and `pnpm`.
- **Same-Origin Streaming Proxy**: Use a lightweight App Router streaming route (`web/src/app/api/[...path]/route.ts`) forwarding all `/api/*` requests to `BACKEND_URL` (default `http://127.0.0.1:8000`) while streaming `response.body` directly (`Cache-Control: no-cache`, `X-Accel-Buffering: no`) and preserving `Set-Cookie` headers. When production Nginx routes `/api/*` directly to FastAPI, the same relative `/api/v1/...` frontend calls work unchanged without hitting Next.js.

### Decision 5: Pure-Data 12-Chart Anti-XSS Renderer & Adaptive Split UX
- **Choice**: Build `web/src/lib/echarts-builder.ts` mapping all 12 `ChartType` enum values (`line`, `bar`, `stacked_bar`, `stacked_area`, `pie`, `dual_axis`, `funnel`, `waterfall`, `heatmap`, `scatter`, `table`, `kpi_card`) purely from validated JSON `ChartSpec` + row arrays + curated muted color palette. No `eval`, `new Function`, or backend-provided JS functions are ever evaluated.
- **Visual & Layout System**:
  - Light professional data workbench palette (`#F8FAFC` canvas, `#FFFFFF` cards, `#E2E8F0` borders, `#0F172A` ink, `#0F766E` teal accent, `#D97706` amber risk banner, `tabular-nums`, CSS custom properties for future dark mode).
  - Adaptive split layout: collapsible left sidebar (`历史对话` / `我的报告` dual tabs + active preferences/permissions popover + admin entry), centered empty-state chat with `Auto`/`Fast`/`Deep` switcher, and slide-out resizable right Interactive Report Canvas (with fullscreen mode, Self-Judge banner, clickable number provenance, 0ms `eligible_chart_types` switcher with disabled-type tooltips, sortable/searchable Data Table tab, and PNG/CSV/Markdown exports).

## Risks / Trade-offs

- **Risk: Snapshot size bloat in PG `chat_turns.chart_snapshots_json`** -> Mitigate by capping snapshots at `2,000` rows per object and `200` chars per cell, storing only objects actually referenced by turn charts/datasets, and noting `truncated: true` clearly when source exceeded 2,000 rows.
- **Risk: Browser refresh during a paused Deep HITL outline or `ask_user` interrupt** -> Mitigate by persisting `pending_interrupt_json` on `chat_sessions` when interrupted and clearing it on resume/cancel so refreshing the page restores the approval card seamlessly.
- **Risk: Bootstrap admin password leakage into repo** -> Mitigate by reading `DATAPILOT_BOOTSTRAP_ADMIN_EMAIL` / `DATAPILOT_BOOTSTRAP_ADMIN_PASSWORD` strictly from environment variables (zero hardcoded credentials in source or tests; `dev`-only demo seeding requires explicit invocation and is refused when `app_env in {"staging", "prod"}`).
- **Risk: Next.js proxy stripping multiple `Set-Cookie` headers or buffering SSE** -> Mitigate by forwarding `headers.getSetCookie()` cleanly and returning `new Response(upstream.body, ...)` without awaiting full body read, verified by unit and live tests.

## Migration Plan

1. Add `fastapi`, `uvicorn[standard]`, `sse-starlette` (runtime) and `httpx` (dev) to `pyproject.toml` and update `uv.lock`.
2. Add the 8 tables to `src/datapilot/db/tables.py` and create Alembic migration `0002_auth_rbac_and_workbench.py` (`down_revision = "0001_initial_foundation"`).
3. Run `alembic upgrade head` against local `datapilot-postgres` (`127.0.0.1:15432`) and verify clean `downgrade`/`upgrade` round-trip.
4. Build `src/datapilot/api/` and `web/` in parallel under strict file ownership, then execute offline unit tests, live PG 17 + MySQL + Doris API E2E tests, frontend typecheck/lint/build/Vitest, browser visual verification, and independent read-only OCR review.
