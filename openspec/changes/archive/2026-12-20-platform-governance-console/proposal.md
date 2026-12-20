## Why

DataPilot currently ships a read-only admin preview that lacks self-service UI workflows for cold-start administrator setup, department creation and member invitations, full user/role/RBAC/RLS CRUD, live datasource management, semantic catalog authoring/YAML import-export, and unified 4-role LLM/Embedding configuration. Users must edit `.env` files, run CLI seed scripts, or touch PostgreSQL tables directly to bootstrap a fresh deployment or govern data assets.

## What Changes

- **Zero-User Cold-Start Setup (`/setup`)**: Detect an empty `users` table on startup/visit and route to a dedicated `/setup` wizard that atomically creates the first active platform super-admin (`is_admin=true`), permanently locking the endpoint once any user exists while preserving `.env` bootstrap compatibility.
- **Self-Registration & Two-Tier Department Governance (`BREAKING` to self-registration default status)**:
  - Simplify `/register` to email, display name, password, and optional invitation code—removing mandatory department selection and approval reasons—and activate registered accounts immediately with **zero data grants** (Fail-Closed).
  - Introduce first-class `departments`, `department_members`, `department_invitations`, and `department_table_grants` tables so any active user can create a department (becoming its department admin / `owner`), switch active departments, and generate expiring/capped invite links or codes.
  - Platform super-admins manage platform infrastructure (datasources, models, global audit) and assign each department's **allowed table ceiling** (`department_table_grants`). Department admins manage their own department's members, invitations, department-scoped roles, and user RLS scopes strictly within their department's table ceiling (never able to escalate beyond it).
- **Full User, Role, Table/Column/PII, and RLS Binding Management**: Upgrade `/api/v1/admin/*` and `/admin` from read-only cards to full CRUD for users (list, edit, enable/disable, password reset, admin toggle), roles (create/edit/delete roles and per-table `allowed_columns` / `pii_columns` / `required_rls_columns` / `fixed_row_filters` / `allow_all_rows`), and user-role / user-RLS bindings.
- **Live Datasource CRUD & Runtime Hot Reload**: Expose super-admin APIs and UI to create, edit, delete, toggle, and test Doris/MySQL datasources with Fernet-encrypted credentials (never returning plaintext passwords), hot-reloading active `WarehouseAdapter` instances into `ToolRuntimeDeps.adapters` without restarting FastAPI.
- **Full Semantic Asset Governance Console**: Expose super-admin APIs and UI for one-click `SemanticDrafter` schema + `value_anchors` scanning, full 6-tab visual form authoring (`tables/columns`, `metrics` with `routes[]`, `terms`, `rules`, `fewshots`, `value_anchors`), schema certification (`draft` → `certified`), single-bundle YAML/JSON dry-run preview & idempotent import/export (reusing `SemanticBundle`), and one-click `semantic_embeddings` index rebuild.
- **Unified 4-Role Model Configuration**: Add PostgreSQL `llm_model_configs` with Fernet-encrypted API keys, single-default fallback + per-role overrides (`reasoning`, `fast`, `judge`, opt-in `embed`), PG-over-`.env` precedence, live connectivity probing, runtime `LlmRouter` hot-reload without restart, and UI prompt to rebuild embeddings when the `embed` model changes.

## Capabilities

### New Capabilities

- `department-governance-and-invitations`: First-class departments, self-service department creation, invite links/codes, active-department switching, platform-assigned department table ceilings, and department-admin scoped role/member/RLS governance.
- `datasource-and-semantic-governance`: Full Doris/MySQL datasource CRUD with live connectivity testing and adapter hot-reload, plus semantic catalog drafting, 6-tab visual CRUD, YAML/JSON dry-run import/export, and one-click embedding rebuild.

### Modified Capabilities

- `auth-and-rbac`: Add atomic zero-user `/setup` initialization; simplify `/register` to immediate-active zero-grant accounts with invite-code join; enforce department table ceiling intersection during Fail-Closed `UserContext` resolution; expand admin APIs from read-only inspection to full user/role/grant CRUD.
- `llm-gateway-and-token-budget`: Add encrypted PostgreSQL-backed four-role model configuration with PG-over-`.env` precedence, connectivity test probe, and runtime `LlmRouter` hot-reload.
- `web-analysis-workbench`: Add `/setup` cold-start page, simplified `/register` page, workbench department switcher/creation/invite-join modal, and full multi-module `/admin` governance console scoped by super-admin vs. department-admin privileges.

## Impact

- **Database (`src/datapilot/db/`)**: New Alembic migration `0003_governance_departments_and_llm_config` adding `departments`, `department_members`, `department_invitations`, `department_table_grants`, and `llm_model_configs` (23 → 28 tables) plus optional `dept_id` column on `roles` for department-scoped roles.
- **Backend (`src/datapilot/api/`, `src/datapilot/llm/`, `src/datapilot/semantic/`)**: New route modules (`routes_setup.py`, `routes_departments.py`, `routes_datasources.py`, `routes_semantic.py`, `routes_models.py`), hot-reloadable runtime adapter & `LlmRouter` management, dry-run/datasource-name-aware `SemanticBundle` import, and embedding batch indexer.
- **Frontend (`web/src/`)**: New `/setup` route, updated `/register` and `/` workbench top bar (department switcher & quick create/join), modular `/admin` console components split cleanly by domain (Users & Departments, Roles & Permissions, Datasources, Semantic Assets, Models, Audit).
- **Dependencies & Compatibility**: Zero new prohibited dependencies (stays on FastAPI, SQLAlchemy 2.0 Core + `psycopg3`, Pydantic v2, `cryptography.fernet`, `pyyaml`, Next.js 15 + Tailwind v4). Existing `.env` bootstrap admin and `DATAPILOT_LLM_*` settings remain fully compatible as fallback defaults.
