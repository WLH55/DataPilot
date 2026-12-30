# Design

## Context

DataPilot has completed Spec A (Fast Path ask loop, SQL guardrails, 0-Token numeric grounding, and 44-case live evaluation) and Spec B (immutable Zstd Parquet externalization, ephemeral `:memory:` DuckDB compute, and PostgreSQL three-table multi-turn persistence under `rev_0006`). Current frontend `web/` only hosts the 6-page semantic governance console (`/domains`..`/publish`) inside a `max-w-7xl` layout and has no visualization engine or frontend unit-test runner.

Spec C delivers the complete browser-based interactive workbench, step-level SSE streaming, zero-JS ECharts visualization governed by physical column types and three-state additivity, permanent PostgreSQL freezing of visual reports, Prompt Cache protection, and `vitest` verification gates — structured as a single cohesive OpenSpec change designed for **Stage 0 contract freeze → Stage 1 two-track `/swarm` parallel development (Backend + Frontend) → Stage 2 integration and live verification**.

## Goals / Non-Goals

**Goals:**
- Freeze exact cross-end contracts in `core/`, `semantic/`, and `db/` (`rev_0007`) so Backend and Frontend implementation tracks can proceed in parallel with zero merge conflicts.
- Propagate physical SQL `data_type` from Layer 1 (`warehouse_table_states.columns_snapshot` → `ColumnAsset` → `ReleasePackage` → `GuardrailContext`) and deterministically derive `ColumnDisplayMeta.value_type` / `semantic_role` even on 0-row queries.
- Unify backend translation, frontend formatting, and `evals/semantic_packs/investment_analysis.yaml` onto canonical English international standard unit codes (`USD`, `CNY`, `%`/`percent`, `ratio_0_1`, `count`).
- Keep fast text Q&A and 44-case eval runs untouched via a default-OFF `enable_visualization` flag; when enabled, allow batch atomic `render_report_block` (with 10-chart dual-enforced Chart Eligibility Matrix, KPI mandatory column binding, `max_steps=14`, and automatic table fallback).
- Freeze all data objects referenced by visual report turns (deduplicated by `obj_id`) into `agent_turns.frozen_objects` for permanent lossless playback, pagination, CSV export, and 0ms chart switching, exposed via a left `[全部对话 | 历史报告]` dual-tab sidebar.
- Protect LLM Prompt Cache by moving the dynamic active `DataObject` manifest out of `messages[0]` into trailing turn context.
- Enforce zero-XSS safety across `web/src/` and add `vitest` offline unit tests into `scripts/verify.py` and CI `web-quality`.

**Non-Goals:**
- `skills/` template library, PG `skills` table, `load_skill` tool, Skills CRUD API, governance Page 7, or unused `ChartSpec.template_id` placeholders (explicitly deferred until a concrete reusable template need emerges).
- LLM token-by-token text streaming (`stream=True` with live tool-call chunk stitching).
- Inline click-to-highlight citation tracing from prose to table rows, PDF/Excel (`.xlsx`) export, or free-text thumbs-down feedback tables (reserved for Spec D).

## Architecture & Parallel Delivery Topology

```text
Stage 0 (Serial Contract Freeze — Single Owner)
  - src/datapilot/core/     : ChartSpec, ReportBlock, ColumnDisplayMeta(+value_type,semantic_role),
                              AgentEventKind(+report_block,error), SessionTurnRecord(+report_blocks,frozen_objects)
  - src/datapilot/semantic/ : ColumnAsset(+data_type), sync.py & store.py publish() physical type enrichment
  - src/datapilot/db/       : tables.py & Alembic rev_0007 (agent_turns.report_blocks + frozen_objects JSONB)
  - evals/semantic_packs/   : investment_analysis.yaml cleaned to canonical English international units
       |
       +--------------------------------------+--------------------------------------+
       v                                      v                                      |
Stage 1A (Backend Track)                      Stage 1B (Frontend Track, web/ only)   |
  - data/guardrails/translator.py +           - App.tsx: / -> /workbench + top mode  |
    data/duckdb_executor.py (role & units)      switcher to /domains../publish       |
  - agent/: render_report_block +             - Left [全部对话 | 历史报告] sidebar    |
    enable_visualization + Prompt Cache tail  - Collapsible Pre-SSO scope/RLS bar    |
  - memory/session_store.py (freeze + list)   - fetch() SSE client + AbortController |
  - api/: /ask/stream + /objects/{id}/rows +  - Default-OFF visualization toggle +   |
    /sessions (GET/DEL) + /reports + 410        bubble table/CSV/convert button      |
  - Backend unit & PG tests                   - On-demand right canvas: ECharts      |
                                                compiler, 10-chart eligibility       |
                                                matrix, 0ms switch, 50-row paging,   |
                                                PNG/CSV export, vitest + verify/CI   |
       |                                      |                                      |
       +--------------------------------------+--------------------------------------+
                                              v
Stage 2 (Integration & End-to-End Verification)
  - uv run python scripts/verify.py (Python + web typecheck/vitest/build)
  - Live SSE proxy verification under Vite on Windows (no buffering)
  - Browser E2E checks + dev_tuning 24-case regression (broke == 0)
```

## Decisions

### Decision 1: Layer 1 Physical `data_type` Propagation & `value_type` / `semantic_role` Derivation
- **Layer 1 Plumbing**:
  - `ColumnAsset` in `src/datapilot/semantic/assets.py` adds optional `data_type: str | None = None`.
  - `src/datapilot/semantic/sync.py` sets `data_type=col.data_type` on newly generated `ColumnAsset` drafts.
  - Inside `SemanticAssetStore.publish()` (`REPEATABLE READ` transaction), load `warehouse_table_states.columns_snapshot` for bound tables and pass a `(table_ref, column_name.casefold()) -> data_type` lookup into `build_release_package()` so every published column gets its latest physical SQL type without forcing manual edits on existing assets. Legacy snapshots without `data_type` deserialize cleanly as `None`.
- **Deterministic Classification** (shared helper consumed by both `ResultTranslator` and `DuckDbExecutor`):
  - **`value_type`**:
    1. Parse physical SQL `data_type` (case-insensitive prefix/token match): `date` / `datetime` / `timestamp` / `time` → `"temporal"`; `bool` / `boolean` / `tinyint(1)` → `"boolean"`; `tinyint` / `smallint` / `int` / `integer` / `bigint` / `largeint` / `float` / `double` / `decimal` / `numeric` → `"numeric"`; `char` / `varchar` / `text` / `string` / `enum` / `json` → `"categorical"`.
    2. For derived expressions or legacy releases with `data_type is None`: inspect SQL AST (numeric arithmetic/aggregations → `"numeric"`; date functions → `"temporal"`) and fallback to first non-null Python runtime value type (`bool` before `int`, `date`/`datetime` → `"temporal"`, `int`/`float`/`Decimal` → `"numeric"`, `str` → `"categorical"`).
  - **`semantic_role`**:
    1. `value_type == "temporal"` or matches `TableAsset.partition_column` → `"temporal"`.
    2. `has_value_anchors is True` or `col_asset.rls_dimension is not None` → `"id"` if `*_id` and not anchor-labeled, else `"dimension"`.
    3. `source_kind == "metric"` or `additivity is not None` → `"measure"`.
    4. Physical/derived column matching `*_id` (or `id`) with `additivity is None` and `unit is None` → `"id"`.
    5. Remaining `value_type == "numeric"` → `"measure"`; remaining `"categorical"` / `"boolean"` → `"dimension"`.

### Decision 2: Canonical English International Standard Unit Formatting
- Neither `src/datapilot/data/guardrails/translator.py` nor `web/src/lib/format.ts` hardcodes Chinese unit aliases. Both implement the identical canonical table (verified by shared test vectors):
  - `%` / `percent` / `pct`: append `%` directly (`44.68 -> "44.68%"`, never multiply by 100).
  - `ratio_0_1`: multiply by `100` then append `%` (`0.4468 -> "44.68%"`).
  - ISO 4217 currency codes: `USD` → `$` (`"$12,345.67"`, axis compact `$12.3K` / `$1.2M` / `$1.5B`), `CNY` → `¥`, `EUR` → `€`, `GBP` → `£`, `JPY` → `¥` (0 decimals on JPY or standard 2 decimals consistent with translator).
  - `count` / `integer` / `int`: integer with thousands separator (`8900 -> "8,900"`).
  - Any other custom unit (e.g., `multiplier`, `micro_usd`, `null`): plain formatted number, with unit displayed in table header / axis title parentheses.
- Clean `evals/semantic_packs/investment_analysis.yaml` from Chinese units (`美元`, `次`, `人`, `倍率`, `微元`, `次/人`) to canonical codes (`USD`, `count`, `multiplier`, `micro_usd`, `count_per_user`) and verify all pack/translator/eval tests stay green.
- To lower authoring friction for business analysts without adding Chinese unit aliases to formatting code, governance forms (`TablesPage` and `MetricsPage`) use a shared Chinese-labeled `UnitSelector` with live formatted previews (saving canonical English codes) and preserve `ColumnAsset.data_type` on column edits; pre-publish linting (`linter.py`) emits a non-blocking `nonstandard_unit_label` warning whenever a column or metric contains Chinese unit text.

### Decision 3: Pure-Data `ChartSpec` / `ReportBlock` & Batch `render_report_block`
- Defined in `src/datapilot/core/visualization.py` (re-exported from `datapilot.core`, Pydantic v2 `ConfigDict(extra="forbid")`, zero JS, no `template_id`):
  - `KpiMetricItem`: `column_key: str`, `label: str`, `row_index: int = 0`, `delta_column_key: str | None = None`, `delta_label: str | None = None`.
  - `ChartEncodings`: `x: str | None = None`, `y: list[str] = []`, `y2: list[str] = []`, `series: str | None = None`.
  - `ChartSort`: `field: str`, `direction: Literal["asc", "desc"] = "asc"`.
  - `ChartSpec`: `chart_type: ChartType` (10 chart types + `table`/`kpi`), `encodings: ChartEncodings`, `sort_by: ChartSort | None = None`, `top_n: int | None = None`, `stacked: bool = False`, `smooth: bool = False`.
  - `ReportBlock` (discriminated union on `kind`):
    - `KpiReportBlock`: `block_id`, `kind="kpi"`, `title`, `obj_id`, `metrics: list[KpiMetricItem]` (`min_length=1`).
    - `ChartReportBlock`: `block_id`, `kind="chart"`, `title`, `obj_id`, `chart_spec: ChartSpec`.
    - `TableReportBlock`: `block_id`, `kind="table"`, `title`, `obj_id`, `columns: list[str] | None = None`, `default_page_size: int = 50`.
- Tool `render_report_block(blocks: list[ReportBlock])`:
  - Only mounted when `enable_visualization=True`.
  - Validates the entire batch atomically (existing active `obj_id`, valid `column_key`s, in-bounds `row_index`, and Chart Eligibility Matrix). Any violation rejects the whole batch with per-block actionable Chinese error messages, increments `tool_errors` (never `sql_failures`), and emits zero partial `report_block` events.
  - When `enable_visualization=True` and the turn completes with at least one non-empty leaf `DataObject` but `report_blocks` is empty (either AI omitted the tool or hit a hard brake), `AgentRunner` deterministically attaches a default `TableReportBlock` bound to the final non-empty leaf object(s).
  - `FastPolicy` uses `max_steps=12` when `enable_visualization=False` and `max_steps=14` when `enable_visualization=True`.

### Decision 4: Dual-Enforced Chart Eligibility Matrix (10 Built-In Views + 5 Hard Red Lines)
- Supported 0ms switchable views: `table`, `kpi`, `bar`, `horizontal_bar`, `line`, `area`, `stacked_bar`, `stacked_area`, `pie`, `donut`, `dual_axis`, `scatter`.
- Hard rules enforced identically in `src/datapilot/core/visualization.py` and `web/src/lib/chartEligibility.ts`:
  1. `additivity == "non_additive"` → forbid `pie`, `donut`, `stacked_bar`, `stacked_area`.
  2. `additivity == "semi_additive"` paired with `temporal` X-axis → forbid `pie`, `donut`, `stacked_bar`, `stacked_area`.
  3. Any negative numeric value in target measure OR `obj.is_truncated is True` → forbid `pie`, `donut`.
  4. Missing `temporal` X-axis column → forbid `line`, `area`, `stacked_area`.
  5. Category row count `> 12` for `pie`/`donut` → allowed **only** when target measure has `additivity == "additive"` (frontend aggregates ranks 11+ into `"其他"`), otherwise forbidden.
  6. Structural prerequisites: `dual_axis` requires `>= 2` measure columns (or explicit `y` + `y2`); `scatter` requires `>= 2` numeric measure columns; `kpi` requires `>= 1` measure column.

### Decision 5: Step-Level SSE Wire Protocol & Background Persistence
- Endpoint `POST /api/v1/agent/ask/stream` (protected by `require_admin_auth`, request schema extends `AgentAskRequest` with `enable_visualization: bool = False`):
  - Pre-stream validation/auth errors still return standard HTTP `401`/`404`/`422` JSON envelopes.
  - Once streaming starts, return FastAPI `StreamingResponse(media_type="text/event-stream")` with headers `Cache-Control: no-cache, no-transform`, `X-Accel-Buffering: no`, `Connection: keep-alive`.
  - Event frames:
    - `event: thinking` / `tool_start` / `tool_result` / `report_block` / `final` / `error` with `data: <json>\n\n`.
    - Heartbeat comment `: ping\n\n` every `15` seconds while idle waiting on LLM/warehouse.
  - **Disconnect semantics**: Run `AgentRunner.run(...)` in an independent `asyncio.Task` feeding an `asyncio.Queue` consumed by the SSE generator. If the HTTP stream disconnects unintentionally (browser refresh/tab close), stop draining to the dead socket while letting the background task finish and commit to PG so refreshing recovers the complete turn. Frontend provides an explicit「停止」button (`AbortController`) to halt client stream consumption immediately.
  - In-stream exceptions (LLM timeout, `409` optimistic lock conflict, unexpected failure) are caught inside the task, pushed as structured `event: error` (`{"code": ..., "message": ..., "request_id": ...}`), and terminate the stream cleanly.

### Decision 6: Full-Snapshot Freezing (`rev_0007`), Paginated Rows API & History Endpoints
- **Alembic `rev_0007`**: Add two columns to `agent_turns`:
  - `report_blocks`: `JSONB`, `nullable=False`, `server_default=text("'[]'::jsonb")`
  - `frozen_objects`: `JSONB`, `nullable=False`, `server_default=text("'{}'::jsonb")`
  - Partial/functional index or lightweight lookup index on `agent_turns (session_id, created_at DESC)` where `jsonb_array_length(report_blocks) > 0` for fast `GET /api/v1/agent/reports`.
- **Freeze Rule**: Only when `len(turn.report_blocks) > 0`, collect distinct `obj_id`s referenced by `turn.report_blocks` and store `frozen_objects[obj_id] = {"frozen_at": iso_utc, "columns": [...], "rows": [...], "value_labels": {...}, "row_count": int, "is_truncated": bool, "lane": str, "sql": str}`. Turns with empty `report_blocks` store `frozen_objects={}` and incur zero PG row storage.
- **Endpoints**:
  - `GET /api/v1/agent/sessions/{session_id}/objects/{obj_id}/rows?offset=0&limit=50&sort_by=&sort_dir=asc`: Validates `require_admin_auth` + `actor == session.actor`. Resolves data from `agent_turns.frozen_objects[obj_id]` first (source=`"frozen_snapshot"`); otherwise validates Parquet freshness via `check_object_invalidation_reason()` and reads from `ParquetStore` (source=`"parquet"`), assembling `value_labels` from the active release's `ValueAnchorAsset`s. If unavailable/expired, returns HTTP `410` with `code="DATA_OBJECT_EXPIRED"` (add `410` status mapping in `src/datapilot/api/responses.py`).
  - `GET /api/v1/agent/sessions?limit=20&offset=0`: Actor-scoped paginated list ordered by `updated_at DESC`, including `session_id`, truncated first-turn title, `domain_code`, `turn_count`, `has_reports`, `updated_at`.
  - `DELETE /api/v1/agent/sessions/{session_id}`: Validates `actor == session.actor`, deletes PG session (cascading turns & objects), and calls `parquet_store.delete_session(session_id)`.
  - `GET /api/v1/agent/reports?limit=20&offset=0`: Actor-scoped paginated list of `agent_turns` with non-empty `report_blocks`, returning `turn_id`, `session_id`, `turn_index`, `title` (first block title or truncated user question), `block_count`, `block_kinds`, `frozen_at` / `created_at`.

### Decision 7: Prompt Cache Tail Migration
- Remove `refresh_system_manifest()` mutation of `messages[0]` in `src/datapilot/agent/budget.py`.
- Keep `messages[0]` 100% byte-identical across all turns of a session.
- Define a deterministic prefix `ACTIVE_OBJECTS_MANIFEST_PREFIX = "[系统上下文·当前会话有效数据对象清单]\n"` and inject/replace a single trailing context message (or attach before the latest model call) immediately ahead of/alongside the current turn without altering `messages[0]`.
- Update `_is_real_user_turn()` in `src/datapilot/agent/budget.py` to return `False` for messages starting with `ACTIVE_OBJECTS_MANIFEST_PREFIX`, guaranteeing `split_messages_for_level2_compression(keep_recent_turns=2)` counts only genuine user turns.

### Decision 8: Frontend Architecture, Zero-XSS ECharts Compiler & `vitest`
- **Routing (`web/src/App.tsx`)**: `/` redirects to `/workbench` (full-height `h-screen` layout); top global bar toggles between `智能问数工作台 (/workbench)` and `语义治理台 (/domains../publish)` without breaking any existing 6-page governance routes.
- **Workbench UX**:
  - Left sidebar: `[+ 新建对话]` + `[全部对话 | 历史报告]` dual tabs + delete session action.
  - Top collapsible Pre-SSO bar (collapsed by default): domain selector (optional auto-route), RLS filter inputs (e.g., `project_id=1,2,3`), `rls_bypass` toggle (default `false`), reference date picker, and `X-Actor` / token modal reuse.
  - Chat column: centered single-column when no report canvas is open; bottom input bar includes explicit `生成可视化报告` toggle (default `false`). When OFF and data objects exist, message footer renders a collapsed data table preview, CSV download, and「一键转为可视化报告」button (fires follow-up turn with `enable_visualization=True` referencing the existing `obj_id`).
  - On-demand right report canvas: slides open when the active turn has `report_blocks` or when a user clicks an entry in `历史报告` (or a report card inside a multi-report session). Renders KPI cards, ECharts charts via a pure-data `compileChartOption(spec, rows, columns, valueLabels)` compiler (strictly zero `eval`, `new Function`, or `dangerouslySetInnerHTML`), 50-row/page paginated tables, 0ms chart switcher bar governed by `evaluateChartEligibility()`, green/yellow lane badge + SQL/lineage drawer, and PNG (`chartInstance.getDataURL`) + UTF-8 BOM CSV export.
- **Dependencies & Testing**: Add `echarts` (tree-shaken `echarts/core` imports), `react-markdown`, `remark-gfm`, and devDependency `vitest`. Add `"test": "vitest run"` to `web/package.json` and wire `pnpm test` into `scripts/verify.py` and `.github/workflows/ci.yml`.

## Risks / Trade-offs

- **[Vite Dev Proxy Buffering SSE on Windows]** → Verify with `curl -N` and browser DevTools Network EventStream during Stage 2; configure Vite proxy `configure` / disable compression for `/api/v1/agent/ask/stream` if buffering is observed.
- **[Cleaning `investment_analysis.yaml` Units May Affect Existing Tests or Local PG Semantics]** → Audit `tests/unit/test_result_translator.py`, `test_investment_analysis_pack.py`, and re-import/publish the updated YAML into local PG before running the Stage 2 `dev_tuning` 24-case regression (`broke == 0`).
- **[Large Frozen Reports Near 10,000 Rows in PG JSONB]** → Because freezing only runs when `enable_visualization=True` and `report_blocks` is non-empty, typical reports are tens to hundreds of rows; `/rows` still slices `offset`/`limit` on the server before returning JSON so the browser never renders thousands of rows at once.
- **[Unintended Disconnect Background Task vs Quick Re-Ask Optimistic Lock]** → Background task commits via existing PG `version` optimistic lock; if a user rapidly retries before the background task finishes, the `409 Conflict` is surfaced cleanly via `event: error` with a retry prompt.

## Migration Plan

1. Run `uv run alembic upgrade head` to apply backward-compatible `rev_0007` (`agent_turns.report_blocks` and `agent_turns.frozen_objects` both have safe defaults `'[]'::jsonb` and `'{}'::jsonb`).
2. Re-import and re-publish `evals/semantic_packs/investment_analysis.yaml` so the active release carries physical `data_type`s and canonical English international units (`USD`, `%`, `count`).
3. Rollback: `uv run alembic downgrade -1` cleanly drops the two additive columns without affecting existing Spec A/B tables or sessions.
