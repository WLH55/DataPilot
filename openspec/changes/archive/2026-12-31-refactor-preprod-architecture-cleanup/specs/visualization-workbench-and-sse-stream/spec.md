# Spec Delta

## MODIFIED Requirements

### Requirement: Step-level SSE streaming endpoint POST /api/v1/agent/ask/stream with post-grounding final delivery
系统 SHALL 提供 `POST /api/v1/agent/ask/stream` 流式接口（使用 FastAPI 原生 `StreamingResponse(media_type="text/event-stream")`，设置 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`，15 秒 `: ping\n\n` 心跳），接受 `mode: "fast" | "deep"`（默认 `"fast"`）与 `enable_visualization`（默认 `True`），并以**统一扁平 JSON 事件帧**实时推送 `thinking`、`tool_start`、`tool_result`、`report_block`（`block`、`replace_previous`）、`waiting_user`（`session_id`、`pending_ask`）、`judge_start`、`judge_result`（`judge_review`）、`error`（`code`、`message`、`request_id`）及 `final`（`session_id`、`answer`、`report_blocks`、`data_objects`、`judge_review`、`grounding_*`、`usage`）事件，不再将 `block`/`pending_ask`/`judge_review` 在顶层与嵌套 `data` 中重复发两遍。前端 `fetch` + `ReadableStream` 解析器 MUST 直接固定请求 `/api/v1/agent/ask/stream` 并按扁平事件契约消费，不保留未使用的 `options.endpoint` 覆盖项或双层拆包/历史 `parsed.detail` / `ev.data.data` 兼容分支；当 `final.report_blocks` 为空时前端 MUST 关闭当前轮次已打开的流式预览画布，且后端兜底表格块在返工清场场景下携带 `replace_previous: true`。

#### Scenario: Streaming endpoint emits flat SSE event frames consumed without double-unwrapping
- **WHEN** 前端以 `POST /api/v1/agent/ask/stream` 发起问数并产出图表块、等待确认或审稿结果
- **THEN** 每个 SSE 事件均以唯一扁平 JSON 帧发出（无顶层与 `data` 字段重复冗余），前端解析器直接消费顶层字段并正确渲染步骤、图表、确认卡片与最终结论

#### Scenario: Final payload report_blocks is authoritative even when empty after revision rollback
- **WHEN** 深度分析返工中断回滚后 `final` 事件下发 `report_blocks: []`
- **THEN** 前端以 `final.report_blocks` 为唯一终态权威清空返工中途流式预览块，不残留过期图表

### Requirement: Paginated object rows endpoint and 410 DATA_OBJECT_EXPIRED contract
系统 SHALL 提供 `GET /api/v1/agent/sessions/{session_id}/objects/{obj_id}/rows` 接口支持按 `offset`、`limit`（默认 `50`、最大 `500`）、`sort_by`、`sort_dir` 分页排序取数：优先读取该对象已定格的 PostgreSQL `frozen_objects` 快照（永久可用），否则按需读取本地 Parquet；当 Parquet 已过期失效且无定格快照时返回 HTTP `410`（`code="DATA_OBJECT_EXPIRED"`）。前端 `DataTableView` 与 `ReportCanvas` 在展示 `DATA_OBJECT_EXPIRED` 提示时 MUST 引导用户重新发起提问或点击气泡内「一键转为可视化报告」，不再出现已删除的「生成可视化报告」勾选框过时文案。

#### Scenario: Expired temporary data displays accurate dual-mode guidance without obsolete checkbox copy
- **WHEN** 临时 Parquet 过期且前端收到 HTTP `410 DATA_OBJECT_EXPIRED`
- **THEN** `DataTableView` 与 `ReportCanvas` 提示用户重新发起提问以获取最新结果，不包含已废弃的「开启「生成可视化报告」」指引

### Requirement: Dual-enforced Chart Eligibility Matrix for 10 built-in 0ms chart types
系统 SHALL 围绕 10 种内置标准图型实施前后端双端一致的图表资格矩阵（前端 `chartEligibility.ts` 与后端 `core/visualization.py` 基于非空 `ColumnDisplayMeta.value_type` 与 `semantic_role` 执行，不再保留 `None` 老数据猜测回退）。当 `chartCompiler.ts` 对长表按 `(xKey, seriesKey)` 透视组装序列时，遇到重复组合键仅在目标指标列严格满足 `additivity === "additive"` 时允许累加；对 `non_additive`、`semi_additive` 及未标注可加性（`null`/`undefined`）列 MUST NOT 静默求和（保留首个非空值，避免比率、DAU 或衍生指标误累加）。

#### Scenario: Chart compiler only sums duplicate cells for strictly additive measures
- **WHEN** 长表结果中存在相同 `(xKey, seriesKey)` 的重复行，且度量列分别为 `non_additive`（如 `roi_6`）、`semi_additive`（如 `dau`）、未标注可加性衍生列（`additivity=null`）与 `additive`（如 `cost`）
- **THEN** `chartCompiler.ts` 仅对 `cost` 求和，而对 `roi_6`、`dau` 与未标注列均保留首值不累加
