# web-analysis-workbench Specification

## Purpose

TBD - created by archiving change api-and-web-workbench. Update after archive.

## Requirements

### Requirement: Same-Origin Streaming Proxy Without SSE Buffering
The Next.js application (`web/`) SHALL proxy all `/api/*` requests through a same-origin streaming route handler (`src/app/api/[...path]/route.ts`) to `BACKEND_URL`, preserving `Cookie`, `Set-Cookie`, `X-Requested-With`, and `Origin` headers while streaming `text/event-stream` responses without buffering.

#### Scenario: Browser SSE chat stream arrives incrementally over same origin
- **WHEN** the browser posts to `/api/v1/chat/stream` on the Next.js origin
- **THEN** the route handler forwards the `dp_session` cookie and CSRF header to FastAPI and streams each SSE event chunk immediately with `Cache-Control: no-cache` and `X-Accel-Buffering: no`

### Requirement: Professional Light-Theme Adaptive Split Analysis Workbench
The Web workbench SHALL implement a cool-white/slate light professional data aesthetic backed by CSS custom property tokens, featuring a collapsible left sidebar (`历史对话` / `我的报告` dual tabs + active permissions/preferences popover), a centered empty-state conversation view with `Auto`/`Fast`/`Deep` mode selector, and a resizable slide-out right Interactive Report Canvas with fullscreen mode.

#### Scenario: Empty session opens centered and glides into split canvas on chart or report output
- **WHEN** an active user starts a new session
- **THEN** the chat input and starter prompts render cleanly centered without an empty right pane
- **AND** once a `chart_block` or report payload arrives, the right Interactive Report Canvas opens smoothly with a draggable divider and fullscreen toggle

#### Scenario: Left chat stays concise while right canvas presents the complete interactive report
- **WHEN** a turn produces charts or a Deep analysis report
- **THEN** the left chat displays the prompt, collapsible SQL transparency pill (showing raw SQL vs RLS-rewritten SQL on expand), inline HITL/preference cards, and a concise summary link without duplicating full report prose
- **AND** the right canvas renders the verified report narrative, amber `Self-Judge` risk banner (when present), interactive chart cards, and sortable/searchable Data Table tab

### Requirement: Pure-Data Anti-XSS 12-Chart ECharts Renderer and 0ms Legal Chart Switching
The frontend SHALL render all 12 `ChartType` enum values (`line`, `bar`, `stacked_bar`, `stacked_area`, `pie`, `dual_axis`, `funnel`, `waterfall`, `heatmap`, `scatter`, `table`, `kpi_card`) purely from validated `ChartSpec` JSON and row data without executing any backend-supplied JavaScript, and SHALL provide 0ms local chart switching constrained strictly by `eligible_chart_types`.

#### Scenario: Legal chart type switches locally in 0ms while ineligible types explain why
- **WHEN** a chart card has `eligible_chart_types=["line", "bar", "table"]` (excluding `pie` and `stacked_bar` for a `non_additive` rate metric)
- **THEN** clicking `bar` or `table` re-renders locally in 0ms with zero backend/LLM calls
- **AND** `pie` and `stacked_bar` appear disabled with a plain-language Chinese tooltip explaining why that chart type is disallowed for the dataset

#### Scenario: Unsafe script strings in chart titles or notes are never executed
- **WHEN** a `ChartSpec` contains HTML or script-like characters in `title` or `note`
- **THEN** the renderer treats all labels strictly as plain text and executes zero dynamic JavaScript

### Requirement: Clickable Grounded Number Provenance, Exports, and Historical Snapshot Banner
The Interactive Report Canvas SHALL highlight grounded numbers from `provenance` metadata so clicking a number highlights its source dataset and matching rows, SHALL support exporting single charts as PNG, datasets as UTF-8 BOM CSV, and full reports as Markdown, and SHALL show a gentle historical snapshot badge when viewing post-TTL saved reports.

#### Scenario: Clicking a verified number opens its source dataset evidence
- **WHEN** a user clicks a highlighted grounded number in the right-hand report narrative
- **THEN** the canvas focuses the corresponding source `obj_id` evidence panel/table and highlights matching rows/values

#### Scenario: Historical report opened after Parquet TTL displays snapshot indicator and stays interactive
- **WHEN** a user opens a saved report from `我的报告` whose object API returns `is_snapshot=true`
- **THEN** the canvas renders all charts, 0ms chart switching, data table, SQL transparency, and exports normally while displaying a gentle `历史快照 · 生成于 <date>` indicator

### Requirement: Authentication, Pending Approval, and 3-Tab Admin Console Pages
The frontend SHALL provide `/login`, `/register`, `/pending`, and admin-gated `/admin` pages matching the backend auth and RBAC flows.

#### Scenario: Self-registered user sees pending screen until approved by admin
- **WHEN** a newly registered user logs in before admin approval
- **THEN** the app routes them to `/pending` showing their submitted application info and logout control without exposing the chat workspace
- **AND** an administrator logging into `/admin` can approve the user with department, role, and RLS scopes in the first tab, inspect role table/column/PII policies in the second tab, and inspect read-only SQL audit logs, traces/tokens, datasources, and semantic tables in the third tab
