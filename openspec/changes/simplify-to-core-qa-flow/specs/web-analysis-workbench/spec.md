## MODIFIED Requirements

### Requirement: Professional Light-Theme Adaptive Split Analysis Workbench
The Web workbench SHALL implement a cool-white/slate light professional data aesthetic backed by CSS custom property tokens, featuring a collapsible left sidebar (session history list, new-session button, a read-only "my data permissions" popover, and an admin entry for administrators), a centered empty-state conversation view without any mode selector, and a resizable right report canvas.

#### Scenario: Empty session opens centered and glides into split canvas on chart output
- **WHEN** an active user starts a new session
- **THEN** the chat input and starter prompts render centered without an empty right pane
- **AND** once a `chart_block` arrives, the right report canvas opens with a draggable divider

#### Scenario: Left chat stays concise while right canvas presents chart and conclusion
- **WHEN** a turn produces charts
- **THEN** the left chat shows the question, a collapsible SQL transparency pill (raw SQL vs RLS-rewritten SQL), streaming step status, and the Markdown conclusion
- **AND** the right canvas renders the conclusion, the chart cards, and a data table tab

## ADDED Requirements

### Requirement: Pure-Data Anti-XSS ECharts Renderer With Legal Chart Switching
The frontend SHALL translate `ChartSpec` pure data into ECharts options inside `echarts-builder.ts` for exactly the seven supported types (`line`, `bar`, `stacked_bar`, `pie`, `dual_axis`, `kpi_card`, `table`), never evaluating strings as code, and SHALL let users switch instantly among the backend-provided eligible chart types without re-querying.

#### Scenario: Switching chart type does not refetch data
- **WHEN** a user switches a chart from `bar` to `line` among the eligible types
- **THEN** the chart re-renders from already-loaded rows without any network request

### Requirement: Login and Five-Panel Modular Admin Console Pages
The frontend SHALL provide only these pages: `/login`, the workbench `/`, and `/admin`. The admin console SHALL retain the modular `AdminConsole.tsx` shell hosting five upgraded panels visible only to administrators: datasources (with `DraftReviewModal` preview-before-commit and drifted-metric warning), models (`ModelsPanel` with reusable encrypted Model Profile Pool and 5-role dropdown binding), semantic catalog (`SemanticCatalogPanel` with cascading searchable table/column pickers, plain-Chinese field hints, and full-type one-click certification / rule toggle), users & roles/RLS (`UsersRolesPanel` with department UI removed), and audit (`AuditPanel` with SQL audit and expandable per-step Trace span latency breakdown). `DepartmentsPanel.tsx` and `DepartmentSwitcherModal.tsx` MUST be removed.

#### Scenario: Non-admin cannot open admin console
- **WHEN** a non-admin user navigates to `/admin`
- **THEN** the page redirects to `/`

#### Scenario: Admin expands a trace row to inspect step timings
- **WHEN** an administrator clicks to expand a Trace row in `AuditPanel`
- **THEN** the UI displays the ordered list of spans from `spans_json` with each step's name, duration in milliseconds, and status

## REMOVED Requirements

### Requirement: Pure-Data Anti-XSS 12-Chart ECharts Renderer and 0ms Legal Chart Switching
**Reason**: Five chart types (`stacked_area`, `funnel`, `waterfall`, `heatmap`, `scatter`) are deferred.
**Migration**: Replaced by "Pure-Data Anti-XSS ECharts Renderer With Legal Chart Switching"; add types back by extending `ChartType` and the builder.

### Requirement: Clickable Grounded Number Provenance, Exports, and Historical Snapshot Banner
**Reason**: These are enhancements outside the main flow.
**Migration**: `lib/provenance.ts`, `lib/export.ts`, and the snapshot banner are deleted.

### Requirement: Authentication, Pending Approval, and 3-Tab Admin Console Pages
**Reason**: Self-registration and approval are removed, and the admin console has evolved into the 5-panel modular governance console.
**Migration**: Replaced by "Login and Five-Panel Modular Admin Console Pages".
