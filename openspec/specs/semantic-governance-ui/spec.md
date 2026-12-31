# semantic-governance-ui Specification

## Purpose

Provides the six-page `Vite + React + TypeScript + Tailwind CSS + shadcn/ui` semantic governance wizard console (`web/`) for managing domains, datasources, preview-first table sync, visual join networks with live probes, metrics with impact and smoke previews, rules/value-anchors/verified-queries, and publish/rollback/YAML/proposal-inbox/playground workflows.

## Requirements

### Requirement: Vite + React + TypeScript governance SPA foundation and safety compliance
The repository SHALL provide the unified frontend under `web/` using `Vite`, `React`, `TypeScript`, `Tailwind CSS`, `shadcn/ui`-style accessible primitives, `TanStack Query`, `Apache ECharts`, `react-markdown`, `remark-gfm`, `vitest`, and `pnpm`. The SPA SHALL default `/` to the interactive workbench (`/workbench`) with a top-level global mode switcher connecting to the 6-page governance console (`/domains`..`/publish`) while preserving all existing governance routes and workflows. Local development SHALL proxy `/api` requests to the FastAPI backend (`http://127.0.0.1:8000` by default). All source files under `web/src/` MUST pass strict TypeScript checking, `vitest` unit tests, Vite production bundling, and `tests/unit/test_architecture_boundaries.py` web XSS safety checks (zero `eval(`, `new Function`, or `dangerouslySetInnerHTML`). Every React Query `listAssets` query key MUST include its `include_disabled` filter parameter so pages showing disabled assets never pollute active-only dropdowns across route switches within `staleTime`. Frontend TypeScript response types (`web/src/lib/types.ts`) MUST accurately match backend API nullability and fields (including nullable `DatasourceTestResult.engine` / `database_name`, without phantom fields or dead envelope types), and shared utilities (`parseRlsText`, HTTP error envelope parsing, and Admin Token modal) MUST be deduplicated into single shared modules.

#### Scenario: Frontend builds cleanly with zero XSS boundary violations
- **WHEN** `pnpm typecheck`, `pnpm test`, `pnpm build`, and `pytest tests/unit/test_architecture_boundaries.py` execute on `web/`
- **THEN** all checks succeed with zero TypeScript, unit test, bundling, or unsafe-pattern errors, and `DatasourceTestResult` safely models failed connection responses returning `null` `engine` or `database_name`

#### Scenario: Persistent workspace shell provides wizard navigation, actor attribution, and token entry
- **WHEN** a user opens the governance console in a browser
- **THEN** the shell displays the 6-step wizard navigation bar, active domain selector, editable `X-Actor` attribution control, open drift alert badge, and a shared admin-token unlock dialog when the API returns `401`

#### Scenario: Default home routes to workbench with global mode switcher to governance console
- **WHEN** a user navigates to `/` in the SPA
- **THEN** the app opens `/workbench` and displays a top-level mode switcher linking directly to `/domains`..`/publish` without breaking any existing governance routes

#### Scenario: Switching between TablesPage and JoinsPage does not leak disabled tables via React Query cache
- **WHEN** a user visits Page 2 (`/tables`, querying `include_disabled=true`) and navigates within 15 seconds to Page 3 (`/joins`, querying `include_disabled=false`)
- **THEN** the two queries use distinct cache keys including `includeDisabled`, so disabled tables never appear in active join dropdowns and Page 2 retains disabled rows on return

### Requirement: Page 1 — Domains dashboard and Datasource management
Page 1 (`/domains`) SHALL display domain cards showing each domain's name, code, current active release version (`vN` or unpublished), asset counts, open drift issue count, and quick actions to create a domain, inspect release history, or trigger 0-second rollback. It SHALL also provide a Datasource management panel/drawer to add or edit Doris/MySQL datasources, test connectivity, toggle status, manually trigger schema drift patrol, refresh watermarks, and inspect open drift issues, using neutral empty/generic form defaults rather than hardcoded private database names or ports (such as `tianji_bi` or `19030`).

#### Scenario: Admin creates a datasource and runs connection test
- **WHEN** a user opens the Add Datasource drawer in Page 1, fills in datasource connection fields, and clicks Save followed by Test Connection
- **THEN** the form starts with neutral defaults (without hardcoded `tianji_bi` or `19030`), calls the datasource REST endpoints, never displays raw passwords after save, and renders both success and failure (`engine=null`) connection test results

#### Scenario: Admin rolls back a domain to an earlier version from Page 1
- **WHEN** a user opens release history on a domain card and confirms rollback to version `v1`
- **THEN** the UI calls the rollback endpoint and refreshes the card to display `v1` as active

### Requirement: Page 2 — Preview-first Table & Column Sync workbench
Page 2 (`/tables`) SHALL allow selecting a datasource and running preview-first table synchronization: clicking Sync first displays the preview diff of discovered tables, columns, and suggested grains before the user confirms commit. It SHALL support registering logical views (`view_sql`), binding tables to the active domain, editing table time/freshness settings (`partition_column`, `timezone`, `lookback_days`, `week_start`, `rls_dimension`, watermark display), and editing columns with physical data-type columns collapsed by default while highlighting Chinese business names, synonyms, conversion notes, `unit`, additivity, and privacy levels.

#### Scenario: Table sync enforces preview before commit
- **WHEN** a user triggers sync for a datasource in Page 2
- **THEN** the UI first sends `preview=true`, displays discovered tables and columns for review, and only writes to PostgreSQL after the user explicitly confirms commit

#### Scenario: Physical column types are collapsed by default in column editor
- **WHEN** a user opens a table's column editor in Page 2
- **THEN** business-facing columns (Chinese name, synonyms, `unit`, additivity, privacy, conversion note) are visible immediately and physical warehouse column metadata can be expanded on demand

### Requirement: Page 3 — Visual Join Network editor and live probe
Page 3 (`/joins`) SHALL allow configuring directed join edges by selecting left/right tables and matching columns via dropdowns, specifying cardinality, optional extra conditions, and Chinese business notes, and clicking a one-click "Live Probe" (`实库测通`) action that calls the probe API and displays live uniqueness verification and fan-out warnings inline.

#### Scenario: Live join probe displays cardinality verification inline
- **WHEN** a user selects a saved join edge in Page 3 and clicks Live Probe
- **THEN** the UI calls `POST /api/v1/semantic/joins/probe` and renders verified cardinality, row counts, and fan-out status next to the edge

### Requirement: Page 4 — Metrics editor with Impact dialog and 1-day Smoke Preview
Page 4 (`/metrics`) SHALL support creating and editing both single-table multi-route metrics (`routes[]` with table, expression, supported dimensions, and performance hints, without unexposed orphan draft fields) and cross-table metrics (dependency list, plain-language formula notes, and certified reference SQL), allowing the English `code` field to be left blank for automatic generation. Before editing or disabling an existing metric, the UI SHALL allow opening an Impact Analysis modal showing dependent assets, and Page 4 SHALL provide a one-click 1-day partition Smoke Preview card showing live sample values and magnitude.

#### Scenario: Disabling a metric shows impact analysis before confirmation
- **WHEN** a user clicks Disable on a metric in Page 4
- **THEN** the UI queries `GET /api/v1/semantic/impact`, displays affected downstream metrics/rules/verified queries in a confirmation dialog, and disables the metric only after confirmation

#### Scenario: Smoke preview renders live metric sample values
- **WHEN** a user triggers Smoke Preview on Page 4 for the active domain
- **THEN** the UI calls the smoke preview endpoint and displays each metric's sample partition date, computed value, and hit-row count

### Requirement: Page 5 — Business Rules, Value Anchors, and Verified Queries
Page 5 (`/rules`) SHALL organize `Rules` (business slang & pitfalls with keyword synonyms and table/metric bindings), `Value Anchors` (minimal code-to-Chinese mappings), and `Verified Queries` (certified golden question/SQL pairs) into three clear sub-tabs under the active domain, supporting blank `code` auto-generation for rules and verified queries and enable/disable toggles.

#### Scenario: Business analyst adds a rule and value anchor without writing English codes
- **WHEN** a user creates a new business rule with Chinese name, synonyms, and filter snippet while leaving `code` blank
- **THEN** the API assigns a generated code and Page 5 displays the newly created active rule immediately

### Requirement: Page 6 — Lint & Publish, YAML I/O, Proposal Inbox, and Retrieval/SQL Playground
Page 6 (`/publish`) SHALL provide four workflow tabs for the active domain:
1. **Lint & Publish**: Run 4-check static lint, view changed-metric smoke preview, publish a new immutable `vN` release, inspect version history with 0-second rollback, and inspect/trigger embedding sync or rebuild.
2. **YAML Import & Export**: Export current domain YAML and import YAML via mandatory dry-run diff preview before commit.
3. **Proposal Inbox**: List `pending` / `approved` / `rejected` proposals from `semantic_proposals`, inspect source SQL and rationale, optionally edit draft payload, and click Approve (write to editable assets) or Reject.
4. **Retrieval & SQL Guardrail Playground**: Run Chinese hybrid retrieval queries (displaying matched tables, metrics, rules, value anchors, and local join paths), run `check-sql` or guarded `run-sql` with optional simulated RLS filters, render dual-track Chinese headers/values, green/yellow lane badges, `EXPLAIN` partition counts, and freshness notices, and expose a one-click "Propose to Semantic Layer" button on yellow-lane results that submits directly into the Proposal Inbox.

#### Scenario: Yellow-lane playground query flows into Proposal Inbox and then editable assets
- **WHEN** a user runs an exploratory yellow-lane SQL query in Page 6 Playground, clicks "Propose to Semantic Layer", submits the proposal form, and then approves it in the Proposal Inbox tab
- **THEN** the proposal first appears as `pending` in Proposal Inbox and, upon approval, transitions to `approved` and appears in the active domain's editable assets ready for lint and publish

#### Scenario: YAML import displays diff preview before committing changes
- **WHEN** a user pastes or uploads YAML content in Page 6 YAML tab and clicks Preview Import
- **THEN** the UI displays the exact added/updated asset diff from `preview=true` and only commits when the user clicks Confirm Import

### Requirement: Guided canonical unit selector and physical data_type preservation in governance forms
治理台的字段编辑弹窗（`TablesPage`）与指标编辑弹窗（`MetricsPage`）SHALL 提供统一的中文语义下拉单位选择器 `UnitSelector`（预置 `USD`/`CNY`/`EUR`/`GBP`/`JPY`/`%`/`ratio_0_1`/`count` 中文标签与自定义入口），并在控件下方实时展示格式化预览示例（底层仍存英文国际标准码）；编辑保存字段时 MUST 原样回传既有物理 SQL 类型 `data_type`，避免清空草稿字段类型。

#### Scenario: Analyst picks Chinese-labeled unit preset with live preview
- **WHEN** 业务分析师在字段或指标弹窗的单位下拉中选择“小数比率·自动×100 (ratio_0_1)”
- **THEN** 下方实时显示 `0.4468 → 44.68%` 预览文案，且提交保存的 `unit` 字段值为英文标准码 `"ratio_0_1"`

#### Scenario: Saving column edit preserves existing physical data_type
- **WHEN** 管理员编辑已有 `data_type: "bigint"` 的字段中文名或单位并点击保存
- **THEN** 提交到后端的字段载荷仍携带 `data_type: "bigint"`，不将其覆盖为 `null`
