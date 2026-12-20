## ADDED Requirements

### Requirement: Shared Cascading Table and Column Pickers Across Governance Forms
The governance console SHALL provide reusable pickers (`FieldHint`, `SearchableTableSelect`, `SearchableTableMultiSelect`, `ColumnSelector`) displaying Chinese `display_name`, monospace `table_fqn`, and dialect badges sourced from the live semantic catalog, while retaining an explicit manual-input escape hatch for uncatalogued tables.

#### Scenario: Cascading column selection and value-anchor suggestions guide permission and semantic forms
- **WHEN** an administrator configures user RLS scopes, role table/column grants, department table ceilings/role grants/member RLS, metric `routes[]`, business rule `applies_to_tables`, few-shot `referenced_tables`, or value anchors
- **THEN** table fields render searchable single/multi dropdowns (with optional `*` wildcard for user RLS) instead of bare textboxes
- **AND** selecting a table dynamically populates `ColumnSelector` with that table's catalog columns (type and description included), disabling `is_forbidden` columns in permission grant matrices and surfacing matching `value_anchors` chips for RLS values

#### Scenario: Manual fallback handles tables not yet imported into the semantic catalog
- **WHEN** an administrator enables the manual input fallback toggle on a table picker
- **THEN** a validated identifier textbox is temporarily shown without breaking existing catalog-backed selection UX

### Requirement: Master-Detail Roles Layout and Two-Pane Permission Matrix
The Roles & Table/Column Grants screen SHALL render a non-overflowing Master-Detail layout (compact left role list showing name, key, scope badge, and grant count; right searchable, scrollable table-grants pane with `min-w-0` containment) and a wide two-pane role editor modal (left searchable table checklist with datasource filter; right column checkbox matrix for `允许列`, `PII 脱敏列`, `必填 RLS 列`, and `允许查全行`).

#### Scenario: Role with 29+ granted tables never overflows the governance console viewport
- **WHEN** an administrator views or edits `admin_analyst` or any role holding 29 or more granted tables on a standard desktop viewport
- **THEN** zero horizontal overflow or clipping occurs in the role list, detail pane, or editor modal
- **AND** `is_forbidden` columns from the semantic catalog are visually marked and disabled from being checked into `allowed_columns`

### Requirement: Plain-Chinese Inline Concept Explanations Across Governance Forms
All governance panels SHALL display clear Chinese labels and concise plain-language helper hints explaining technical concepts without requiring external documentation.

#### Scenario: Admins see actionable Chinese guidance on key domain controls
- **WHEN** an administrator opens datasource, table, column, metric, business rule, or value-anchor forms
- **THEN** inline hints explain: `全表上限行` (MySQL `EXPLAIN` full-scan limit) and `最大分区（天）` (Doris/large-table span limit), `事实表 (fact)` vs `维表 (dimension)` anti-fanout roles, column additivity (`维度 none` / `可加` / `半可加` / `不可加`), optional metric display unit (defaulting empty rather than `USD`) and `表路由 routes[]`, business rule severity (`error` / `warning` / `info` feeding prompt and Deep `Self-Judge` rather than hard SQL AST blocking), and value-anchor literal mapping purpose

### Requirement: Clean New-Analysis Empty State and Searchable Catalog Drawer
The workbench empty state (`ChatPane.tsx`) SHALL keep its welcome header and composer pinned cleanly inside the top viewport without vertical-center scroll clipping, auto-focus the composer on `+ 新建分析`, and present authorized tables and certified metrics inside a searchable, dialect-filterable Catalog Drawer/Modal rather than expanding 29+ cards inline.

#### Scenario: Clicking New Analysis resets cleanly and opens catalog in a searchable drawer
- **WHEN** a user clicks `+ 新建分析` after viewing a session or opening the catalog
- **THEN** the workbench immediately resets to a clean, unclipped empty state with the composer textarea focused and any catalog drawer closed
- **AND** opening `可查数据目录` opens a searchable drawer/modal with `数据表` and `认证指标` tabs plus dialect filtering; clicking any table or metric inserts a starter prompt into the composer and closes the drawer
