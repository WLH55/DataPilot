## 1. Database Schema & Model Profile Registry Backend

- [x] 1.1 Add `llm_model_profiles` table and nullable `profile_id` FK (`ON DELETE SET NULL`) on `llm_model_configs` in `src/datapilot/db/tables.py`, and author Alembic migration `src/datapilot/db/migrations/versions/0004_llm_model_profiles.py` with clean `upgrade()` / `downgrade()` (<= 1.5h)
- [x] 1.2 Extend `src/datapilot/db/llm_configs.py` with profile CRUD (`list_profiles`, `create_profile`, `update_profile`, `delete_profile` returning `MODEL_PROFILE_IN_USE` with `bound_roles` when referenced), `profile_id` resolution ahead of legacy inline and `.env` fallback, and `model_type` compatibility validation raising `INVALID_MODEL_TYPE_FOR_ROLE` (<= 2h)
- [x] 1.3 Update `src/datapilot/api/routes_models.py` to expose `POST/PUT/DELETE /api/v1/admin/models/profiles*`, `POST /api/v1/admin/models/profiles/{profile_id}/test`, enriched `GET /api/v1/admin/models` (`profiles` + `slots` + `embed_index_status`), and `profile_id` binding + hot reload in `PUT /api/v1/admin/models` (<= 1.5h)
- [x] 1.4 Add backend unit/API tests in `tests/unit/` covering profile encryption/redaction, `MODEL_PROFILE_IN_USE` (HTTP 409), `INVALID_MODEL_TYPE_FOR_ROLE` (HTTP 422), legacy inline + `.env` fallback, and live probe overrides (<= 1.5h)

## 2. Read-Only Datasource Scan Preview & Selective Commit Backend

- [x] 2.1 Implement read-only `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-preview` in `src/datapilot/api/routes_semantic.py` using `SemanticDrafter.draft_tables()`, diffing against existing `semantic_tables` / `semantic_columns` to emit `sync_state` (`new | unchanged | drifted`), `existing_status`, `added_columns`, `removed_columns`, candidate `tables[]`, `anchors[]`, `sampling_circuit_opened`, and `errors` with zero DB writes (<= 1.5h)
- [x] 2.2 Implement `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-commit` accepting selected reviewed `tables[]`, `anchors[]`, `target_status` (`draft | certified`), and `rebuild_embeddings`, preserving certified metadata unless edited, retaining existing `/draft` route compatibility, and returning commit counts (<= 1.5h)
- [x] 2.3 Add backend unit/API tests in `tests/unit/` verifying `draft-preview` performs zero writes, accurately flags `new` / `unchanged` / `drifted` tables, and `draft-commit` persists only selected tables and matching value anchors with optional certification (<= 1h)

## 3. Frontend API Types, Shared Pickers & Inline Concept Hints

- [x] 3.1 Update `web/src/lib/types.ts` and `web/src/lib/api.ts` for model profiles, `draft-preview` / `draft-commit`, and optional semantic catalog status filtering (<= 1h)
- [x] 3.2 Create reusable components under `web/src/components/admin/pickers/`: `FieldHint.tsx`, `SearchableTableSelect.tsx` (with optional `*` wildcard and manual fallback toggle), `SearchableTableMultiSelect.tsx` (removable chips), and `ColumnSelector.tsx` (single dropdown / grouped checkbox matrix disabling `is_forbidden` columns + optional `value_anchors` chips) (<= 2h)

## 4. Governance Console Panels & Layout Overhaul

- [x] 4.1 Rebuild `web/src/components/admin/ModelsPanel.tsx` into a top reusable Model Pool (`对话模型` / `向量模型` badges, bound role chips, masked key preview, `+ 新增模型` modal, test/edit/delete) and bottom 5-role dropdown binder, adding anti-autofill attributes (`autoComplete="off"`, `autoComplete="new-password"`, non-auth field names, read-only-until-focus key input) (<= 2h)
- [x] 4.2 Create `web/src/components/admin/DraftReviewModal.tsx` and update `web/src/components/admin/DatasourcesPanel.tsx` so 「扫描表结构」 opens preview review (`new` / `drifted` pre-selected, inline table/column editing, anchor preview, `存为草稿` / `直接认证` commit, and one-click jump to filtered `SemanticCatalogPanel`); add plain-Chinese `FieldHint` descriptions for `全表上限行` and `最大分区（天）` (<= 2h)
- [x] 4.3 Upgrade `web/src/components/admin/SemanticCatalogPanel.tsx` with `状态筛选` (`all | draft | certified | incompatible`), initial filter props from `AdminConsole.tsx`, optional partition-protection toggle (default OFF for `dimension`, cascading column dropdown), shared pickers across metric `routes[]` / rules `applies_to_tables` / few-shots `referenced_tables` / value anchors, and plain-Chinese `FieldHint` text (empty default unit instead of `USD`, `fact`/`dimension`, additivity states, rule severity `error`/`warning`/`info`, value anchor purpose) (<= 2h)
- [x] 4.4 Refactor `web/src/components/admin/UsersRolesPanel.tsx` Roles tab to a non-overflowing Master-Detail layout (`min-w-0`, searchable grant list) and wide two-pane column checkbox matrix modal locking `is_forbidden` columns; upgrade User Permissions modal to searchable department dropdown and cascading table → column → value-anchor RLS pickers (<= 2h)
- [x] 4.5 Wire the shared cascading table/column pickers and plain-Chinese `FieldHint` labels into `web/src/components/admin/DepartmentsPanel.tsx` (department table ceilings, department-scoped roles, and member RLS scopes) (<= 1.5h)

## 5. Workbench Empty-State Fix & Searchable Catalog Drawer

- [x] 5.1 Fix the `justify-center` + `overflow-y-auto` scroll-clipping bug in `web/src/components/ChatPane.tsx`, add composer auto-focus via reset signal from `web/src/app/page.tsx` on `+ 新建分析`, and replace the inline 29-card catalog preview with a searchable, dialect-filterable Catalog Drawer/Modal (`数据表` / `认证指标` tabs; click inserts starter prompt and closes drawer) (<= 1.5h)

## 6. Verification & Quality Gates

- [x] 6.1 Add frontend Vitest coverage under `web/src/` for shared pickers (search filter, manual fallback, `is_forbidden` lock), `ModelsPanel` type filtering & anti-autofill attributes, `DraftReviewModal` selective commit, Master-Detail roles layout, and `ChatPane` Catalog Drawer + `+ 新建分析` focus/reset (<= 1.5h)
- [x] 6.2 Apply migration `0004` against local PostgreSQL (`alembic upgrade head`) and run full verification gates: `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, `uv run pytest -m "not eval and not integration"`, plus `pnpm --dir web lint`, `pnpm --dir web typecheck`, `pnpm --dir web test`, and `pnpm --dir web build` (<= 1h)
