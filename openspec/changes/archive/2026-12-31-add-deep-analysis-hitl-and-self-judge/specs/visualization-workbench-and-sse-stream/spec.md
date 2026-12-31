# Spec Delta

## MODIFIED Requirements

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

### Requirement: Step-level SSE streaming endpoint POST /api/v1/agent/ask/stream with post-grounding final delivery
系统 SHALL 提供受 `require_admin_auth` 保护的 `POST /api/v1/agent/ask/stream`（基于 FastAPI 原生 `StreamingResponse`，响应头含 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`，每 15 秒发送 `: ping\n\n` 心跳），接受 `mode: "fast" | "deep"`（默认 `"fast"`）与 `enable_visualization`（默认 `True`）。接口实时推送 `thinking`、`tool_start`、`tool_result`、`report_block`、`judge_start` 与 `judge_result` 事件；若深度模式触发 `ask_user` 暂停，MUST 发送携带 `session_id` 与 `pending_ask` 的 `event: waiting_user` 并优雅结束当前流等待用户后续恢复；正常完成时最终回答 MUST 通过 0-Token 核查（深度模式另过 `Self-Judge`）后再通过 `event: final`（携带可选 `judge_review`）一次交付；流开始后异常 MUST 转为结构化 `event: error`。客户端意外断连时后台默认继续跑完本轮并落库，前端同时支持显式中止请求。

#### Scenario: Stream delivers live steps, judge progress, and grounded final answer
- **WHEN** 已鉴权客户端以 `mode="deep"` 请求 `POST /api/v1/agent/ask/stream`
- **THEN** 服务端依次流式推送 `thinking`、`tool_start`/`tool_result`、`report_block`、`judge_start`/`judge_result`，待 0-Token 与 `Self-Judge` 完成后再发送包含最终文本、`session_id` 与 `judge_review` 的 `event: final`

#### Scenario: Deep mode ask_user emits waiting_user event and ends stream cleanly
- **WHEN** `mode="deep"` 流式请求中模型调用 `ask_user` 提交分析大纲
- **THEN** 服务端推送 `event: waiting_user`（含 `session_id` 与 `pending_ask` 详情）后正常结束本次流连接，不发出 `event: final` 或 `event: error`

#### Scenario: In-stream error emits structured error event instead of broken chunk
- **WHEN** 流已发送 HTTP `200` 响应头后发生上游异常或会话乐观锁冲突
- **THEN** 生成器捕获异常并向客户端输出包含错误码与可读信息的 `event: error` 帧后优雅结束流

#### Scenario: Unintended client disconnect still persists completed turn
- **WHEN** 客户端在流式响应执行中途关闭页面断开连接（非显式取消）
- **THEN** 后台协程继续完成本轮推理并将最终回答、报告块与审稿结果持久化到 PostgreSQL，用户刷新重进会话即可看到完整结果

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

#### Scenario: Frontend SSE client uses fetch ReadableStream with AbortController stop control
- **WHEN** 用户在工作台发起提问并在执行中途点击「停止」按钮
- **THEN** 前端通过 `fetch` 携带 `Authorization` 与 `X-Actor` 请求 `/api/v1/agent/ask/stream` 并实时渲染步骤流（含 `waiting_user` / `judge_start` / `judge_result`），点击「停止」时通过 `AbortController` 立即中止前端流读取
