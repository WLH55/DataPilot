## Why

Real-world testing of the DataPilot workbench and governance console revealed severe usability blockers: forms force admins to type physical table and column names by hand, one-click datasource scanning silently writes drafts to PostgreSQL without preview or review, model config lacks a reusable model pool and suffers browser credential autofill, the roles page overflows horizontally with 29+ tables, technical concepts lack plain-Chinese inline explanations, and clicking `+ 新建分析` clips the welcome header above the viewport when the catalog is expanded.

## What Changes

- **Model Profile Registry & Role Binding**: Add PostgreSQL table `llm_model_profiles` and nullable `profile_id` FK on `llm_model_configs` (migration `0004_llm_model_profiles.py`), exposing CRUD + test APIs under `/api/v1/admin/models/profiles` while preserving legacy inline slot overrides and `.env` fallback. Rebuild `ModelsPanel.tsx` into a top model pool + bottom 5-role selector with strict `chat`/`embedding` type checks and browser anti-autofill attributes.
- **Preview-Before-Commit Datasource Scan**: Add read-only `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-preview` and selective `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-commit` while retaining the existing `/draft` route for backward compatibility. Add `DraftReviewModal.tsx` for table/column review, inline edits, anchor previews, commit mode selection, and one-click jump to filtered semantic assets. Add status filtering in `SemanticCatalogPanel.tsx`.
- **Cascading Table/Column Pickers & Roles Master-Detail Layout**: Create shared pickers (`FieldHint`, `SearchableTableSelect`, `SearchableTableMultiSelect`, `ColumnSelector`) and wire them across user RLS, role grants, department ceilings/roles/RLS, metric `routes[]`, business rule `applies_to_tables`, few-shot `referenced_tables`, and value anchors (with optional manual entry fallback). Replace the overflowing role card grid with a Master-Detail view and wide two-pane column checkbox matrix locking `is_forbidden` columns.
- **Optional Partition Protection & Plain-Chinese Concept Help**: Convert table partition/time protection into an explicit optional toggle (default OFF for `dimension`, optional for `fact`, cascading column dropdown). Add concise plain-Chinese labels and helper text across datasources, tables, columns, metrics, rules, and value anchors.
- **Workbench Empty-State Fix & Catalog Drawer**: Fix the `justify-center` + `overflow-y-auto` clipping bug in `ChatPane.tsx`, auto-focus the composer on `+ 新建分析`, and move the 29-card catalog preview into a searchable, dialect-filterable drawer/modal that inserts starter prompts on click.

## Capabilities

### New Capabilities
- None.

### Modified Capabilities
- `llm-gateway-and-token-budget`: Add reusable encrypted model profile pool, role-to-profile binding with `model_type` enforcement, `MODEL_PROFILE_IN_USE` deletion guard, and browser anti-autofill UI.
- `semantic-catalog-retrieval-and-skills`: Add read-only scan preview (`draft-preview`) with schema-drift diffing, selective commit (`draft-commit`), semantic status filtering, and optional partition-protection UI semantics.
- `web-analysis-workbench`: Add shared cascading table/column pickers, Master-Detail roles & two-pane permission matrix, plain-Chinese inline concept hints, `+ 新建分析` viewport fix, and searchable Catalog Drawer.

## Impact

- **Database**: Alembic migration `0004_llm_model_profiles.py`; `src/datapilot/db/{tables,llm_configs}.py`.
- **Backend API**: `src/datapilot/api/{routes_models,routes_semantic,runtime_reload}.py`.
- **Frontend**: `web/src/lib/{api,types}.ts`, `web/src/components/{ChatPane,AdminConsole}.tsx`, `web/src/components/admin/{ModelsPanel,DatasourcesPanel,DraftReviewModal,SemanticCatalogPanel,UsersRolesPanel,DepartmentsPanel}.tsx`, new `web/src/components/admin/pickers/*`.
- **Tests**: Unit/API tests in `tests/unit/` and Vitest suites in `web/src/`.

## Out of Scope

- New warehouse dialects or partition formats beyond existing `date` and `int_yyyymmdd`.
- Multi-tier table classifications beyond `fact` and `dimension`.
- Changes to Layer 2 SQL AST guardrail logic or persistent multi-user draft staging tables.
