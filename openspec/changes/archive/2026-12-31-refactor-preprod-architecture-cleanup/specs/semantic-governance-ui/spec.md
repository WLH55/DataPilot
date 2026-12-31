# Spec Delta

## MODIFIED Requirements

### Requirement: Vite + React + TypeScript governance SPA foundation and safety compliance
The repository SHALL provide the semantic governance frontend under `web/` using `Vite`, `React`, `TypeScript`, `Tailwind CSS`, `shadcn/ui`-style accessible primitives, `TanStack Query`, and `pnpm`. Local development SHALL proxy `/api` requests to the FastAPI backend (`http://127.0.0.1:8000` by default). All source files under `web/src/` MUST pass strict TypeScript checking, Vite production bundling, and `tests/unit/test_architecture_boundaries.py` web XSS safety checks (zero `eval(`, `new Function`, or `dangerouslySetInnerHTML`). Every React Query `listAssets` query key MUST include its `include_disabled` filter parameter so pages showing disabled assets never pollute active-only dropdowns across route switches within `staleTime`. Frontend TypeScript response types (`web/src/lib/types.ts`) MUST accurately match backend API nullability and fields (including nullable `DatasourceTestResult.engine` / `database_name`, without phantom fields or dead envelope types), and shared utilities (`parseRlsText`, HTTP error envelope parsing, and Admin Token modal) MUST be deduplicated into single shared modules.

#### Scenario: Frontend builds cleanly with zero XSS boundary violations
- **WHEN** `pnpm typecheck`, `pnpm test`, `pnpm build`, and `pytest tests/unit/test_architecture_boundaries.py` execute on `web/`
- **THEN** all checks succeed with zero TypeScript, bundling, or unsafe-pattern errors, and `DatasourceTestResult` safely models failed connection responses returning `null` `engine` or `database_name`

#### Scenario: Persistent workspace shell provides wizard navigation, actor attribution, and token entry
- **WHEN** a user opens the governance console in a browser
- **THEN** the shell displays the 6-step wizard navigation bar, active domain selector, editable `X-Actor` attribution control, open drift alert badge, and a shared admin-token unlock dialog when the API returns `401`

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

### Requirement: Page 4 — Metrics editor with Impact dialog and 1-day Smoke Preview
Page 4 (`/metrics`) SHALL support creating and editing both single-table multi-route metrics (`routes[]` with table, expression, supported dimensions, and performance hints, without unexposed orphan draft fields) and cross-table metrics (dependency list, plain-language formula notes, and certified reference SQL), allowing the English `code` field to be left blank for automatic generation. Before editing or disabling an existing metric, the UI SHALL allow opening an Impact Analysis modal showing dependent assets, and Page 4 SHALL provide a one-click 1-day partition Smoke Preview card showing live sample values and magnitude.

#### Scenario: Disabling a metric shows impact analysis before confirmation
- **WHEN** a user clicks Disable on a metric in Page 4
- **THEN** the UI queries `GET /api/v1/semantic/impact`, displays affected downstream metrics/rules/verified queries in a confirmation dialog, and disables the metric only after confirmation

#### Scenario: Smoke preview renders live metric sample values
- **WHEN** a user triggers Smoke Preview on Page 4 for the active domain
- **THEN** the UI calls the smoke preview endpoint and displays each metric's sample partition date, computed value, and hit-row count
