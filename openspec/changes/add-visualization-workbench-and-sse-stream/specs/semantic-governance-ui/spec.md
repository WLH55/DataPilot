# Spec Delta

## MODIFIED Requirements

### Requirement: Vite + React + TypeScript governance SPA foundation and safety compliance
The repository SHALL provide the unified frontend under `web/` using `Vite`, `React`, `TypeScript`, `Tailwind CSS`, `shadcn/ui`-style accessible primitives, `TanStack Query`, `Apache ECharts`, `react-markdown`, `remark-gfm`, `vitest`, and `pnpm`. The SPA SHALL default `/` to the interactive workbench (`/workbench`) with a top-level global mode switcher connecting to the 6-page governance console (`/domains`..`/publish`) while preserving all existing governance routes and workflows. Local development SHALL proxy `/api` requests to the FastAPI backend (`http://127.0.0.1:8000` by default). All source files under `web/src/` MUST pass strict TypeScript checking, `vitest` unit tests, Vite production bundling, and `tests/unit/test_architecture_boundaries.py` web XSS safety checks (zero `eval(`, `new Function`, or `dangerouslySetInnerHTML`).

#### Scenario: Frontend builds cleanly with zero XSS boundary violations
- **WHEN** `pnpm typecheck`, `pnpm test`, `pnpm build`, and `pytest tests/unit/test_architecture_boundaries.py` execute on `web/`
- **THEN** all checks succeed with zero TypeScript, unit test, bundling, or unsafe-pattern errors

#### Scenario: Persistent workspace shell provides wizard navigation, actor attribution, and token entry
- **WHEN** a user opens the governance console in a browser
- **THEN** the shell displays the 6-step wizard navigation bar, active domain selector, editable `X-Actor` attribution control, open drift alert badge, and an admin-token unlock dialog when the API returns `401`

#### Scenario: Default home routes to workbench with global mode switcher to governance console
- **WHEN** a user navigates to `/` in the SPA
- **THEN** the app opens `/workbench` and displays a top-level mode switcher linking directly to `/domains`..`/publish` without breaking any existing governance routes
