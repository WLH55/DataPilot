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

## ADDED Requirements

### Requirement: Guided canonical unit selector and physical data_type preservation in governance forms
治理台的字段编辑弹窗（`TablesPage`）与指标编辑弹窗（`MetricsPage`）SHALL 提供统一的中文语义下拉单位选择器 `UnitSelector`（预置 `USD`/`CNY`/`EUR`/`GBP`/`JPY`/`%`/`ratio_0_1`/`count` 中文标签与自定义入口），并在控件下方实时展示格式化预览示例（底层仍存英文国际标准码）；编辑保存字段时 MUST 原样回传既有物理 SQL 类型 `data_type`，避免清空草稿字段类型。

#### Scenario: Analyst picks Chinese-labeled unit preset with live preview
- **WHEN** 业务分析师在字段或指标弹窗的单位下拉中选择“小数比率·自动×100 (ratio_0_1)”
- **THEN** 下方实时显示 `0.4468 → 44.68%` 预览文案，且提交保存的 `unit` 字段值为英文标准码 `"ratio_0_1"`

#### Scenario: Saving column edit preserves existing physical data_type
- **WHEN** 管理员编辑已有 `data_type: "bigint"` 的字段中文名或单位并点击保存
- **THEN** 提交到后端的字段载荷仍携带 `data_type: "bigint"`，不将其覆盖为 `null`
