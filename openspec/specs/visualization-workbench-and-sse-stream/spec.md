# visualization-workbench-and-sse-stream Specification

## Purpose
Provides zero-JS pure-data `ChartSpec`/`ReportBlock` visualization contracts, batch atomic `render_report_block` execution with a dual-enforced 10-chart Chart Eligibility Matrix, step-level SSE streaming, paginated object row and session/report history APIs, lossless PostgreSQL full-snapshot report freezing, and an on-demand interactive Web workbench with 0ms ECharts switching.

## Requirements

### Requirement: Pure-data ChartSpec and ReportBlock contracts with mandatory KPI column binding
系统 SHALL 在 `core/` 定义零 JavaScript 的纯数据 Pydantic v2 模型 `ChartSpec` 与 `ReportBlock`（`kind` 仅允许 `kpi`、`chart`、`table`，不预留未使用的 `template_id` 字段）。所有 `kpi` 块的主指标值及可选环比列（`delta_column_key`）MUST 强制绑定当前会话有效数据对象的 `(obj_id, column_key, row_index)`，严禁模型填写静态数值字符串绕过 0-Token 核查。

#### Scenario: KPI block rejects static numeric value and accepts column binding
- **WHEN** 构造一个包含手填静态数字字符串（如 `value: "$86,420"`）的 `kpi` 报告块，以及一个绑定 `obj_id="obj_2"`、`column_key="total_cost"`、`row_index=0` 的 `kpi` 报告块
- **THEN** 含静态数值字符串的块被契约校验拒绝；纯列绑定的 `kpi` 块校验通过并可携带可选 `delta_column_key`

#### Scenario: ChartSpec forbids executable JS or formatter strings
- **WHEN** 尝试向 `ChartSpec` 传入任意未定义字段或包含 JS 函数/HTML 脚本片段的渲染配置
- **THEN** Pydantic 严格模式（`extra="forbid"`）直接拒绝该 `ChartSpec`

### Requirement: Batch atomic render_report_block tool and table fallback when visualization is enabled
系统 SHALL 提供 `render_report_block` 原子工具，支持单次批量提交 `blocks: list[ReportBlock]` 并对整批执行原子校验（引用 `obj_id` 存在性、列存在性、KPI `row_index` 越界及图表资格矩阵）；任一块不合法时 MUST 整批打回并返回逐块精确错误指引供模型自纠。若 `Self-Judge` 返工期间模型再次调用 `render_report_block`，系统 MUST 用修正后的新报告块替换返工前草稿块避免新旧图混排。在 `mode="fast"` 自主画图模式下，若模型判断无需画图而未调用 `render_report_block`，系统 MUST NOT 强行包装表格块弹开右栏或污染历史报告；仅在 `mode="deep"` 产出非空数据对象且因硬刹车未及出块（或显式“一键转可视化报告”请求）时，系统才自动将末端非空数据对象兜底包装为交互 `table` 块输出。

#### Scenario: Batch submission succeeds atomically and emits report_block events
- **WHEN** 模型一次调用 `render_report_block` 批量提交 1 组 `kpi` 块、1 张合规 `dual_axis` 图表块与 1 张 `table` 块
- **THEN** 全部 3 个块在 1 次工具调用内通过校验、记录到当前轮次 `report_blocks`，并实时发出 `report_block` 事件

#### Scenario: Single invalid block rejects entire batch atomically
- **WHEN** 模型批量提交 3 个块，其中第 2 个图表块将 `non_additive` 列 `roi_6` 配成 `pie` 饼图
- **THEN** 整批提交被原子拒绝，不向前端推送半成品块，并返回具体块号、列名与违规规则供模型修正重传

#### Scenario: Fast mode autonomous omission keeps chat clean while deep mode hard-brake falls back to table
- **WHEN** `mode="fast", enable_visualization=True` 下模型查出单值 `obj_1` 并主动不调用 `render_report_block`；对比 `mode="deep"` 下模型查出 `obj_1` 后触达步数硬刹车未调用 `render_report_block`
- **THEN** 前者返回 `report_blocks=[]` 与 `frozen_objects={}` 不弹出右栏不写入历史报告；后者自动将 `obj_1` 兜底包装为交互 `table` 块输出并定格

### Requirement: Dual-enforced Chart Eligibility Matrix for 10 built-in 0ms chart types
后端 `render_report_block` 与前端画布 MUST 基于非空 `ColumnDisplayMeta.value_type` 与 `semantic_role` 同步执行同一套图表资格矩阵（不再保留 `None` 老数据猜测回退），支持 10 种内建常规视图 0ms 本地切换（`table`、`kpi`、`bar`、`horizontal_bar`、`line`、`area`、`stacked_bar`、`stacked_area`、`pie`/`donut`、`dual_axis`、`scatter`），并硬拦截 5 条红线：① `non_additive` 禁 `pie`/`donut`/`stacked_bar`/`stacked_area`；② `semi_additive` 沿 `temporal` 轴禁堆叠/饼图；③ 含负数或 `is_truncated=True` 禁饼图/环图；④ 无 `temporal` 轴禁 `line`/`area`；⑤ 分类超 12 行切饼图仅 `additive` 列允许前端合并 Top-10+其他。当 `chartCompiler.ts` 对长表按 `(xKey, seriesKey)` 透视组装序列时，遇到重复组合键仅在目标指标列严格满足 `additivity === "additive"` 时允许累加；对 `non_additive`、`semi_additive` 及未标注可加性（`null`/`undefined`）列 MUST NOT 静默求和（保留首个非空值）。

#### Scenario: Non-additive ROI blocks pie and stacked charts on both backend and frontend
- **WHEN** 数据对象包含 `additivity="non_additive"` 的 `roi_6` 列，模型请求绘制 `pie` 或用户在前端试图切换至 `stacked_area`
- **THEN** 后端拦截该请求并返回中文原因；前端工具栏自动将饼图/环图/堆叠图按钮置灰并在悬浮提示中说明不可加比率不能做占比或堆叠

#### Scenario: Legal chart types switch locally in 0ms without LLM or warehouse calls
- **WHEN** 前端已加载 `obj_1`（含时间列 `stat_date`、可加列 `cost` 与不可加列 `roi_6`），用户从 `dual_axis` 切换为 `bar` 或 `table`
- **THEN** 前端在本地直接重新编译 ECharts 配置或切换分页表格视图，零后端 HTTP 请求、零大模型调用

#### Scenario: Truncated or negative series disables pie and over-12-row additive merges Top-10
- **WHEN** 结果含负值或 `is_truncated=True` 时检查饼图资格；或某 20 行未截断正值 `additive` 费用表切换至 `pie`
- **THEN** 前者禁用饼图与环图；后者允许切换为饼图并将第 11–20 行自动聚合为“其他”切片展示

#### Scenario: Chart compiler only sums duplicate cells for strictly additive measures
- **WHEN** 长表结果中存在相同 `(xKey, seriesKey)` 的重复行，且度量列分别为 `non_additive`（如 `roi_6`）、`semi_additive`（如 `dau`）、未标注可加性衍生列（`additivity=null`）与 `additive`（如 `cost`）
- **THEN** `chartCompiler.ts` 仅对 `cost` 求和，而对 `roi_6`、`dau` 与未标注列均保留首值不累加

### Requirement: Step-level SSE streaming endpoint POST /api/v1/agent/ask/stream with post-grounding final delivery
系统 SHALL 提供受 `require_admin_auth` 保护的 `POST /api/v1/agent/ask/stream`（基于 FastAPI 原生 `StreamingResponse`，响应头含 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`，每 15 秒发送 `: ping\n\n` 心跳），接受 `mode: "fast" | "deep"`（默认 `"fast"`）与 `enable_visualization`（默认 `True`），并以**统一扁平 JSON 事件帧**实时推送 `thinking`、`tool_start`、`tool_result`、`report_block`（`block`、`replace_previous`）、`waiting_user`（`session_id`、`pending_ask`）、`judge_start`、`judge_result`（`judge_review`）、`error`（`code`、`message`、`request_id`）及 `final`（`session_id`、`answer`、`report_blocks`、`data_objects`、`judge_review`、`grounding_*`、`usage`）事件，不再将 `block`/`pending_ask`/`judge_review` 在顶层与嵌套 `data` 中重复发两遍。若深度模式触发 `ask_user` 暂停，MUST 发送 `event: waiting_user` 并优雅结束当前流；正常完成时最终回答 MUST 通过 0-Token 核查（深度模式另过 `Self-Judge`）后再通过 `event: final` 一次交付；流开始后异常 MUST 转为结构化 `event: error`。客户端意外断连时后台默认继续跑完本轮并落库。前端 `fetch` + `ReadableStream` 解析器 MUST 直接固定请求 `/api/v1/agent/ask/stream` 并按扁平事件契约消费，不保留未使用的 `options.endpoint` 覆盖项或双层拆包/历史 `parsed.detail` / `ev.data.data` 兼容分支；当 `final.report_blocks` 为空时前端 MUST 关闭当前轮次已打开的流式预览画布，且后端兜底表格块在返工清场场景下携带 `replace_previous: true`。

#### Scenario: Streaming endpoint emits flat SSE event frames consumed without double-unwrapping
- **WHEN** 已鉴权客户端以 `mode="deep"` 请求 `POST /api/v1/agent/ask/stream` 并产出图表块、等待确认或审稿结果
- **THEN** 每个 SSE 事件均以唯一扁平 JSON 帧发出（无顶层与 `data` 字段重复冗余），前端解析器直接消费顶层字段并依次渲染步骤、图表、确认卡片、审稿结果与最终结论

#### Scenario: Deep mode ask_user emits waiting_user event and ends stream cleanly
- **WHEN** `mode="deep"` 流式请求中模型调用 `ask_user` 提交分析大纲
- **THEN** 服务端推送扁平 `event: waiting_user`（含 `session_id` 与 `pending_ask` 详情）后正常结束本次流连接，不发出 `event: final` 或 `event: error`

#### Scenario: Final payload report_blocks is authoritative even when empty after revision rollback
- **WHEN** 深度分析返工中断回滚后 `final` 事件下发 `report_blocks: []`
- **THEN** 前端以 `final.report_blocks` 为唯一终态权威关闭当前轮次预览画布，不残留过期图表

#### Scenario: In-stream error emits structured error event instead of broken chunk
- **WHEN** 流已发送 HTTP `200` 响应头后发生上游异常或会话乐观锁冲突
- **THEN** 生成器捕获异常并向客户端输出包含错误码与可读信息的 `event: error` 帧后优雅结束流

#### Scenario: Unintended client disconnect still persists completed turn
- **WHEN** 客户端在流式响应执行中途关闭页面断开连接（非显式取消）
- **THEN** 后台协程继续完成本轮推理并将最终回答、报告块与审稿结果持久化到 PostgreSQL，用户刷新重进会话即可看到完整结果

### Requirement: Paginated object rows endpoint and 410 DATA_OBJECT_EXPIRED contract
系统 SHALL 提供受 `require_admin_auth` 保护且校验 `actor` 归属的 `GET /api/v1/agent/sessions/{session_id}/objects/{obj_id}/rows`（支持 `offset`、`limit` 分页默认 50 最大 500 及 `sort_by`/`sort_dir` 排序），优先读取已定格的 PostgreSQL `frozen_objects` 快照（永久可用），否则按需读取本地 Parquet，返回原始数值 `rows`、列元信息 `columns`、按列聚合的编码中文译名表 `value_labels`、来源标记（`frozen_snapshot` 或 `parquet`）与总行数。若无定格快照且本地 Parquet 已失效或清理，MUST 返回 HTTP `410` 与错误码 `DATA_OBJECT_EXPIRED`；前端 `DataTableView` 与 `ReportCanvas` 在展示 `DATA_OBJECT_EXPIRED` 提示时 MUST 引导用户重新发起提问或点击气泡内「一键转为可视化报告」，不再出现已删除的「生成可视化报告」勾选框过时文案。

#### Scenario: Endpoint returns raw numeric rows, value_labels, and pagination metadata
- **WHEN** 同一 `actor` 请求 `GET /api/v1/agent/sessions/{sid}/objects/obj_1/rows?offset=0&limit=50`
- **THEN** 接口返回 HTTP `200` 统一信封，其中 `rows` 为 JSON 安全原始数值、`value_labels` 提供编码列中文映射（如 `slot: {"2": "Search Top"}`），并附带 `total_rows` 与 `columns`

#### Scenario: Expired non-frozen Parquet returns HTTP 410 DATA_OBJECT_EXPIRED
- **WHEN** 普通纯文字会话的 `obj_1` 超过 24 小时 TTL 或跨越自然日被清理，且无 PG 定格快照，用户请求其 `/rows` 接口
- **THEN** 接口返回 HTTP `410` 统一信封，错误码为 `DATA_OBJECT_EXPIRED`

#### Scenario: Expired temporary data displays accurate dual-mode guidance without obsolete checkbox copy
- **WHEN** 临时 Parquet 过期且前端收到 HTTP `410 DATA_OBJECT_EXPIRED`
- **THEN** `DataTableView` 与 `ReportCanvas` 提示用户重新发起提问以获取最新结果，不包含已废弃的「开启「生成可视化报告」」指引

#### Scenario: Cross-actor access to object rows is rejected
- **WHEN** 不同 `actor` 请求他人会话下的 `objects/{obj_id}/rows`
- **THEN** 接口拒绝访问并返回权限拒绝错误，不泄漏任何数据行

### Requirement: Lossless PostgreSQL full-snapshot freezing for turns with report blocks
系统 SHALL 通过 Alembic `rev_0007` 为 `agent_turns` 新增 `report_blocks` JSONB（默认 `'[]'::jsonb`）与 `frozen_objects` JSONB（默认 `'{}'::jsonb`）。当且仅当本轮产出非空 `report_blocks` 时，系统 MUST 将报告块引用的全部数据对象按 `obj_id` 去重，将其原始数值行、`columns`、`value_labels` 与定格时间戳 `frozen_at` 全量写入 `frozen_objects` 实现永久定格；未产出报告块的普通纯文字轮次 MUST 保持 `frozen_objects={}` 仅走 24 小时本地 Parquet。

#### Scenario: Visual report turn freezes deduplicated bound objects permanently
- **WHEN** 一轮可视化报告产出 1 个 KPI 块与 1 张双轴图（均绑定 `obj_1`），以及 1 张明细表（绑定 `obj_2`）
- **THEN** `agent_turns.report_blocks` 保存 3 个块定义，`agent_turns.frozen_objects` 按 `obj_id` 去重保存 `obj_1` 与 `obj_2` 的完整行数据、`value_labels` 与 `frozen_at`，即使 24 小时后本地 Parquet 被清理仍可完整回看、分页与 0ms 切图

#### Scenario: Non-report text turn writes zero rows into frozen_objects
- **WHEN** 用户在关闭可视化开关模式下完成一轮查数并产出 `obj_1`
- **THEN** `agent_turns.report_blocks` 为 `[]`、`frozen_objects` 为 `{}`，PG 不存储业务数据行

### Requirement: Session management and historical report listing APIs
系统 SHALL 提供受 `require_admin_auth` 保护且按 `actor` 隔离的 3 个极薄管理接口：`GET /api/v1/agent/sessions`（按 `updated_at` 倒序分页列出当前用户历史会话）、`DELETE /api/v1/agent/sessions/{session_id}`（级联删除 PG 会话记录并清理对应本地 Parquet 目录），以及 `GET /api/v1/agent/reports`（直接查询 `agent_turns` 中 `report_blocks` 非空的轮次，返回 `turn_id`、`session_id`、报告标题、块数量与定格时间，不新建重复报告表）。

#### Scenario: Session list and delete obey actor isolation and clean Parquet files
- **WHEN** 用户 `alice` 调用 `GET /api/v1/agent/sessions` 与 `DELETE /api/v1/agent/sessions/{sid}`
- **THEN** 列表仅返回 `alice` 自己的会话；删除成功后 PG 会话记录及对应本地 Parquet 目录一并移除，且 `bob` 无法删除 `alice` 的会话

#### Scenario: Historical report list returns turns with report_blocks across multi-report sessions
- **WHEN** 同一条会话的第 2 轮与第 5 轮各生成了 1 份可视化报告，调用 `GET /api/v1/agent/reports`
- **THEN** 接口按时间倒序返回这两份报告条目（含 `session_id`、`turn_index`、标题、块数与 `frozen_at`），不返回无报告块的纯文字轮次

### Requirement: On-demand interactive workbench UI, default-off visualization toggle, and historical report sidebar
前端 `web/` SHALL 提供以 `/workbench` 为 `/` 默认首页的智能问数工作台（顶部切换至既有 6 页治理台），包含：左侧 `[全部对话 | 历史报告]` 双 Tab 边栏、顶部可折叠 Pre-SSO 范围与权限条（业务模块、RLS 过滤、`rls_bypass` 默认关闭、基准日期、`X-Actor`）、输入框底部精简的 **`[ 极速问数 (默认) | 深度分析 ]`** 二选一模式切换器（移除手动「生成可视化报告」勾选框，由 AI 在两种模式下自主决定是否输出可视化报告块；无报告块时保持居中单栏对话，气泡带折叠表/CSV/「一键转可视化报告」；产出报告块或点击历史报告时按需展开右侧画布，提供 ECharts 零 XSS 渲染、10 图型资格矩阵 0ms 切图、50 行/页分页表、SQL/绿黄标/血缘抽屉及 PNG/CSV 导出）。当会话处于 `waiting_user` 时，工作台 MUST 渲染内联大纲确认卡片（含快捷选项按钮与「取消本次分析」按钮，刷新或切换会话后可完整还原）；当轮次含 `judge_review` 时，工作台 MUST 在对话气泡与右侧报告画布清晰展示审稿状态徽章或可展开审稿提示横幅。

#### Scenario: Dual-mode switcher replaces manual visualization toggle and supports autonomous visuals
- **WHEN** 用户在默认「极速问数」模式下提问单值查询（AI 不画图）或趋势查询（AI 主动调 `render_report_block`），或切换到「深度分析」发起多维归因
- **THEN** 输入框底部仅显示 `[极速问数 | 深度分析]` 二选一；单值查询保持居中单栏并提供折叠表与「一键转可视化报告」按钮，AI 主动出图或深度报告自动展开右侧画布并永久定格

#### Scenario: Paused waiting_user outline card survives reload and supports quick reply or cancel
- **WHEN** 深度分析触发 `waiting_user` 暂停后用户刷新页面并重新打开该会话
- **THEN** 聊天区完整还原大纲确认卡片与快捷选项；点击选项或在底部输入框直接回复即原位续跑，点击「取消本次分析」调用 `cancel-ask` 解除暂停状态

#### Scenario: Persisted judge_review banner renders on both live and historical deep reports
- **WHEN** 用户完成一份深度报告或从左侧「历史报告」Tab 打开过往深度报告（含 `pass` / `revised` / `caveat_only` / `degraded` 审稿记录）
- **THEN** 气泡与右侧报告画布顶部均正确渲染对应的审稿状态徽章与可展开审稿意见或降级提示

#### Scenario: Clicking an entry in Historical Reports tab restores frozen canvas directly
- **WHEN** 用户切换到左侧「历史报告」Tab 并点击两周前的一份报告
- **THEN** 工作台加载对应会话记录并立即将右侧画布定位至该轮定格报告，图表、50 行/页表格分页、PNG/CSV 导出与 0ms 切图全部可用

#### Scenario: Frontend SSE client uses fetch ReadableStream with AbortController stop control
- **WHEN** 用户在工作台发起提问并在执行中途点击「停止」按钮
- **THEN** 前端通过 `fetch` 携带 `Authorization` 与 `X-Actor` 请求 `/api/v1/agent/ask/stream` 并实时渲染步骤流（含 `waiting_user` / `judge_start` / `judge_result`），点击「停止」时通过 `AbortController` 立即中止前端流读取
