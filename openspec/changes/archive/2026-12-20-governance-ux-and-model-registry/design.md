## Context

Following the delivery of `platform-governance-console` and `tianji-evals-and-semantic-pack`, hands-on testing with the 30-table `tianji_bi` warehouse exposed five concrete UX and architecture friction points:

1. **Model configuration** (`llm_model_configs` + `ModelsPanel.tsx`) stores only 5 fixed role slots inline, so admins cannot maintain a reusable pool of endpoints (e.g., OpenRouter, DeepSeek, Jina, local vLLM) and switch roles via dropdown. Browser password managers also autofill login credentials into `model` and `api_key` inputs.
2. **Datasource scanning** (`POST /api/v1/admin/semantic/datasources/{datasource_id}/draft`) invokes `SemanticDrafter.draft_tables()` and immediately upserts all discovered tables into PostgreSQL with zero preview, selection, or diff feedback.
3. **Permission & semantic forms** across `UsersRolesPanel.tsx`, `DepartmentsPanel.tsx`, and `SemanticCatalogPanel.tsx` rely on raw comma-separated textboxes for table names, column names, and RLS values, while the 2-column role card grid overflows when a role holds 29+ granted tables.
4. **Domain concepts & table partition controls** expose raw technical defaults (`DATE`, `90`, `USD`, `fact`/`dimension`, `none`/`additive`/`semi_additive`/`non_additive`, `error`/`warning`/`info`, value anchors) with little or no plain-Chinese explanation.
5. **Workbench empty state** (`ChatPane.tsx`) combines `justify-center` with `overflow-y-auto` and expands 29 table cards inline below the composer, pushing the welcome heading and textarea above the top scroll edge when the catalog is opened or `+ 新建分析` is clicked.

Constraints:
- Preserve existing Layer 1–4 domain boundaries (`AGENTS.md`): zero changes to SQL AST guardrail enforcement logic or engine-specific branching in `data/guardrails/`.
- Maintain backward compatibility for existing `/draft` API consumers and legacy inline `llm_model_configs` rows.
- All API keys and passwords remain Fernet-encrypted via `CredentialCipher`; plaintext/ciphertext values never leave the backend.

## Goals / Non-Goals

**Goals:**
- Introduce a reusable encrypted model profile pool (`llm_model_profiles`) with typed role bindings (`chat` vs `embedding`) and immediate `LlmRouter` hot reload.
- Split automated warehouse drafting into read-only `draft-preview` (with schema-drift diffing) and selective `draft-commit`, backed by an interactive `DraftReviewModal`.
- Unify table/column selection into 4 shared cascading pickers and replace the overflowing role cards with a Master-Detail view plus wide two-pane column matrix.
- Make table partition/time protection an explicit optional toggle and add plain-Chinese inline explanations across governance forms.
- Fix the `ChatPane.tsx` scroll-clipping bug, auto-focus composer on `+ 新建分析`, and move catalog browsing into a searchable drawer/modal.

**Non-Goals:**
- Adding new warehouse dialects beyond Doris/MySQL or new partition formats beyond `date` and `int_yyyymmdd`.
- Expanding `table_role` beyond `fact` and `dimension`.
- Introducing a persistent multi-user draft staging table in PostgreSQL (preview stays stateless/read-only until admin commits).
- Modifying Layer 2 SQL AST guardrail algorithms or `evals/` grading rules.

## Decisions

### 1. Two-Tier Model Pool Schema (`0004_llm_model_profiles.py`)
- **Schema**:
  - New table `llm_model_profiles` in `src/datapilot/db/tables.py`:
    - `id` (`Text`, PK, UUID string)
    - `name` (`Text`, `unique=True`, `nullable=False`)
    - `model_type` (`Text`, `nullable=False` — `"chat"` | `"embedding"`)
    - `base_url` (`Text`, `nullable=False`)
    - `encrypted_api_key` (`Text`, `nullable=True`)
    - `model` (`Text`, `nullable=False`)
    - `timeout_sec` (`Float`, `nullable=True`)
    - `max_retries` (`Integer`, `nullable=True`)
    - `description` (`Text`, `nullable=False`, server default `''`)
    - `created_by` / `updated_by` (`Text`, `nullable=False`, server default `''`)
    - `created_at` / `updated_at` (`DateTime(timezone=True)`, server default `now()`)
  - Alter `llm_model_configs` to add nullable `profile_id` (`Text`, `ForeignKey("llm_model_profiles.id", ondelete="SET NULL")`).
- **Resolution precedence**: For each role slot (`default`, `reasoning`, `fast`, `judge`, `embed`):
  1. If `slot.profile_id` is set and profile exists, use the profile's `base_url`, decrypted `api_key`, `model`, `timeout_sec`, `max_retries`.
  2. Else fall back to legacy inline columns on `llm_model_configs` for that slot.
  3. For non-`embed` roles, fall back to the resolved `default` slot, then `.env` (`DATAPILOT_LLM_*`).
  4. `embed` remains disabled unless explicitly enabled with a valid `embedding` profile or legacy inline/env config.
- **Validation & Safety**:
  - `PUT /api/v1/admin/models` validates `profile.model_type`: `chat` only for `default | reasoning | fast | judge`, `embedding` only for `embed`. Mismatch raises HTTP 422 `INVALID_MODEL_TYPE_FOR_ROLE`.
  - `DELETE /api/v1/admin/models/profiles/{profile_id}` checks references in `llm_model_configs`; if any role binds it, returns HTTP 409 `MODEL_PROFILE_IN_USE` with `bound_roles`.
- **Browser Anti-Autofill**:
  - Apply `autoComplete="off"` on `<form>` and text inputs, `autoComplete="new-password"` on API key inputs, explicit non-auth `name` attributes (e.g., `dp_llm_model_name`, `dp_llm_api_key_token`), and a read-only-until-focus guard on API key inputs in `ModelsPanel.tsx`.
- **Alternative considered**: Keeping 5 fixed slots with collapsible edit modals. Rejected because admins cannot maintain multiple candidate endpoints (e.g., switching between OpenRouter free and DeepSeek paid in one click).

### 2. Stateless Read-Only `draft-preview` + Selective `draft-commit`
- **Backend endpoints** (`src/datapilot/api/routes_semantic.py`):
  - `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-preview` runs `SemanticDrafter.draft_tables(table_names)` without opening a write transaction. It reads existing `semantic_tables` (+ `semantic_columns`) for `datasource_id`, computes `sync_state` (`"new"` when missing, `"unchanged"` when `schema_fingerprint` matches, `"drifted"` when fingerprint differs), `existing_status`, `added_columns`, `removed_columns`, and returns candidate `tables`, `anchors`, `sampling_circuit_opened`, and `errors`.
  - `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-commit` accepts `{tables: TableCatalogEntry[], anchors: ValueAnchor[], target_status: "draft" | "certified", rebuild_embeddings: bool}`. It validates every entry via Pydantic v2, filters `anchors` to match committed `table_fqn`s, upserts only submitted tables/anchors via `SemanticStore` (preserving `certified` metadata unless explicitly changed), optionally promotes newly committed tables to `certified`, and optionally runs `rebuild_embeddings()` if `embed` is configured.
  - Existing `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft` remains unchanged for backward compatibility.
- **Frontend flow**:
  - `DatasourcesPanel.tsx` button label becomes 「扫描表结构」 and opens `DraftReviewModal.tsx` with preview results.
  - Default selection checks `new` and `drifted` tables (`unchanged` unchecked). Admins can expand any table to inline-edit `display_name`, `table_role`, optional partition protection toggle, column `is_forbidden` / `is_pii` / `additivity` / `description`, and inspect sampled value anchors.
  - After commit, a banner/toast button switches `AdminConsole.tsx` directly to the `semantic` section with `datasource_id` and `status` filter pre-applied. `SemanticCatalogPanel.tsx` gains a `状态筛选` dropdown (`全部 / draft / certified / incompatible`).
- **Alternative considered**: Adding a separate `semantic_draft_staging` table. Rejected as over-engineering since scan latency is seconds and single-admin preview-and-commit requires zero extra schema state.

### 3. Shared Cascading Pickers & Master-Detail Roles Layout
- Create `web/src/components/admin/pickers/`:
  - `FieldHint.tsx`: consistent label + plain-Chinese helper line/tooltip wrapper.
  - `SearchableTableSelect.tsx`: searchable single-select dropdown displaying `display_name`, monospace `table_fqn`, and dialect badge; supports optional `allowWildcard` (`* 全部表`) and `allowManualFallback` toggle for uncatalogued tables.
  - `SearchableTableMultiSelect.tsx`: searchable multi-select rendering removable pill chips (for `applies_to_tables` and `referenced_tables`).
  - `ColumnSelector.tsx`: accepts `columns` of the currently selected table (with `data_type`, `description`, `is_forbidden`, `is_pii`) and renders either a searchable single `<select>`/popover (value anchor / RLS / partition column) or grouped checkbox matrix (role/department column grants). `is_forbidden` columns are visually badged and disabled from selection in `allowed_columns`. Also supports optional clickable `value_anchors` chips for RLS values.
- **Layout fix in `UsersRolesPanel.tsx`**:
  - Role tab adopts a Master-Detail grid (`grid-cols-1 lg:grid-cols-[300px_minmax(0,1fr)] gap-4`) with strict `min-w-0` on panes, compact left role cards (name, key, system/dept badge, table count), and right searchable scrollable table-grants list.
  - Role edit modal becomes a wide two-pane matrix (`max-w-5xl`, `grid-cols-1 md:grid-cols-[300px_minmax(0,1fr)]`): left searchable table checklist (with datasource filter & select-all/clear), right per-table column checkboxes (`允许列`, `PII 脱敏列`, `必填 RLS 列`, `允许查全行`).
  - User permissions modal uses a searchable department dropdown and cascading table → column → value-anchor RLS rows.
- **Consistent adoption**: Reuse the same pickers in `DepartmentsPanel.tsx` (table ceilings, dept roles, member RLS) and `SemanticCatalogPanel.tsx` (metric `routes[]`, rule `applies_to_tables`, few-shot `referenced_tables`, value anchors, table partition column).

### 4. Optional Partition Protection & Inline Plain-Chinese Concept Help
- Table editor modal splits partition/time protection behind an explicit toggle (`开启大表时间/分区范围保护（可选）`):
  - Defaults OFF for `dimension` tables (and turns OFF automatically when switching a table with empty `partition_column` to `dimension`), sending `partition_column: null` and `max_partition_span_days: null`.
  - When ON, renders `ColumnSelector` for `partition_column`, `partition_format` selector (`DATE / YYYY-MM-DD` or `INT / YYYYMMDD`), and optional `max_partition_span_days` (blank = unlimited).
- Plain-Chinese inline `FieldHint` copy added across forms:
  - Datasource: `全表上限行` (MySQL `EXPLAIN` full-scan safety cap) and `最大分区（天）` (Doris/large-table partition span cap).
  - Table: `事实表 (fact)` vs `维表 (dimension)` (防多事实表直连数据翻倍).
  - Column: `维度 (none)` / `可加` / `半可加` / `不可加`.
  - Metric: `展示单位（可选）` (default empty, not `USD`) and `表路由 routes[]` (告诉 AI 该指标可从哪些表查询及优先级).
  - Business Rule: `严重禁令 (error)` / `注意事项 (warning)` / `背景说明 (info)` (explicitly noting these guide Agent reasoning and Deep `Self-Judge` review, whereas hard SQL blocking is enforced by AST guardrails).
  - Value Anchor: 「业务大白话 ↔ 库中真实编码映射」（如 `美国 ↔ US`）.

### 5. Workbench Empty-State Viewport Fix & Searchable Catalog Drawer
- `web/src/components/ChatPane.tsx`:
  - Replace `justify-center overflow-y-auto` on the empty-state `<main>` with a top-aligned scrollable container (`flex h-full min-w-0 flex-1 flex-col items-center overflow-y-auto px-5 py-10` with `my-auto` only on the compact centered inner card, or safe vertical padding `pt-12 pb-10`) so tall content never clips above `scrollTop = 0`.
  - Accept a `composerResetKey` (or `focusSignal`) prop bumped on `+ 新建分析` in `web/src/app/page.tsx` to close any open Catalog Drawer and focus the composer `<textarea>`.
  - Replace the inline collapsible 29-card block with a compact trigger button opening a **Catalog Drawer/Modal** (`数据表` / `认证指标` tabs, search box, dialect filter pills). Clicking any table or metric populates the composer with a grounded starter question and closes the drawer.

## Risks / Trade-offs

- **[Risk] Large draft-preview payload on databases with hundreds of tables** → Keep `SemanticDrafter`'s existing circuit breaker and `sample_limit`; allow optional `table_names` filter in `draft-preview` and keep UI list collapsed by default (expanding one table's columns on demand).
- **[Risk] Migration downgrade or partial state with `profile_id`** → `profile_id` is nullable with `ON DELETE SET NULL` and legacy inline columns remain untouched, so existing deployments continue working identically before any profile is created, and downgrading `0004` cleanly drops the FK column and `llm_model_profiles` table.
- **[Risk] Forbidden column accidentally granted via manual fallback** → Backend `enforce_department_table_ceiling` and Layer 2 `resolve_user_context` continue subtracting `semantic_columns.is_forbidden` on every request regardless of UI state; the UI lock is defense-in-depth UX.
- **[Risk] Browser autofill heuristics ignoring `autoComplete="off"`** → Combine `autoComplete="off"` on form/text fields, `autoComplete="new-password"` on key inputs, non-auth `name` attributes, and read-only-until-focus activation for password/API-key inputs.

## Migration Plan

1. Apply Alembic migration `0004_llm_model_profiles.py` (`alembic upgrade head`). Zero downtime and zero destructive edits to existing rows in `llm_model_configs`.
2. Restart backend (`uvicorn`) so new `/api/v1/admin/models/profiles*` and `/api/v1/admin/semantic/datasources/*/draft-{preview,commit}` routes are served.
3. Rebuild/restart frontend (`web/`). Existing `.env` and legacy inline model configs continue working until admins optionally create profiles in the new Model Pool and bind roles.
4. Rollback: revert app binaries and optionally run `alembic downgrade -1` (since `0004` only adds a nullable column and a new table, existing inline configs remain intact).

## Open Questions

- None. All five architectural and UX decisions were resolved in `/grill-me`.
