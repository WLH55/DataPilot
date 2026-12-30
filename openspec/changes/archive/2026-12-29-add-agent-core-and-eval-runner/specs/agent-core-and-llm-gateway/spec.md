# Spec Delta

## Purpose

Defines the zero-framework core contracts, OpenAI-compatible multi-role LLM gateway, pure business-agnostic Agent async orchestration loop with incremental visibility whitelisting and semantics-aware 0-Token numeric grounding, and three-layer thin API/CLI entry points for DataPilot Spec A.

## ADDED Requirements

### Requirement: Lightweight cross-phase core contracts within strict import whitelist
系统 SHALL 在 `src/datapilot/core/` 提供零重型外部依赖的跨期共享契约（`Additivity`、`ColumnSourceKind`、`GuardrailLane`、`ColumnDisplayMeta`、`DataObjectMeta`、`ChatMessage`、`AgentEvent` 与 `SessionStore` 协议），且严格满足 `core/` 导入白名单（仅允许标准库、`pydantic`、`pydantic_settings`、`cryptography` 与 `datapilot.core.*`）。既有下游路径 MUST 保持兼容再导出。

#### Scenario: Core contracts pass architecture whitelist guard
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py`
- **THEN** `src/datapilot/core/` 零违规通过导入白名单校验，且 `DataObjectMeta`、`ChatMessage`、`AgentEvent`、`SessionStore` 与 `ColumnDisplayMeta` 可被各层直接引用

#### Scenario: Existing guardrails imports remain backward compatible
- **WHEN** 既有模块从 `datapilot.data.guardrails.models` 导入 `ColumnDisplayMeta`、`ColumnSourceKind` 或 `GuardrailLane`
- **THEN** 导入正常成功且指向与 `datapilot.core` 相同的类型定义

### Requirement: Unified OpenAI-compatible chat gateway and role-based routing
系统 SHALL 在 `src/datapilot/llm/` 基于已安装的 `AsyncOpenAI` 提供统一对话模型网关与环境变量驱动的角色路由（主模型环境变量 `DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_API_KEY`、`DATAPILOT_LLM_MODEL` 默认承担 `reasoning` 角色；可选 `DATAPILOT_LLM_FAST_*` 与 `DATAPILOT_LLM_JUDGE_*` 未配置时自动回落主模型），提供 `complete()` 接口并预留 `stream()` 接口，且不新增第三方重试或分词依赖。

#### Scenario: Optional sub-roles fall back to main model automatically
- **WHEN** 仅配置主模型 `DATAPILOT_LLM_*` 而未配置 `DATAPILOT_LLM_FAST_*` 或 `DATAPILOT_LLM_JUDGE_*`
- **THEN** 请求 `fast` 与 `judge` 角色均自动路由至主模型客户端，不报错中断

#### Scenario: Partial role configuration fails fast
- **WHEN** 某个角色仅配置了 `BASE_URL` 而缺失 `API_KEY` 或 `MODEL`
- **THEN** 启动加载配置时立即抛出 `ConfigurationError` 并指明缺失的环境变量名

### Requirement: Gateway retry, secret sanitization, and cross-vendor normalization
对话模型网关 MUST 使用标准库对 HTTP `429`、`5xx` 与临时网络超时执行有限次数指数退避重试；所有异常消息 MUST 将原始及 URL 编码形态的 API Key 替换为 `***`；并兼容清洗省略 `tool_call.id`、空参数字符串与 `reasoning_content` 等厂商差异，完整提取并在后续轮次原样回传 `ChatToolCall` / `ChatMessage` 上的厂商扩展 `extra_content`（例如 Gemini 3/4 OpenAI 兼容接口返回的 `extra_content.google.thought_signature`）以防止多轮工具回环报 HTTP 400，同时真实透传 `usage.prompt_tokens` 与 `usage.completion_tokens`。

#### Scenario: Retry succeeds after transient 429 or 5xx error
- **WHEN** 上游接口首次返回 HTTP `429` 或 `503` 且第二次正常返回
- **THEN** 网关在有限退避后自动重试并成功返回标准化响应及真实 `usage` 统计

#### Scenario: API key is redacted from error details
- **WHEN** 上游调用抛出包含明文或 URL 编码 API Key 的异常
- **THEN** 抛出的网关异常文本中对应密钥均被替换为 `***`，不发生密钥泄漏

#### Scenario: Missing tool_call id and empty arguments normalize cleanly
- **WHEN** 兼容接口返回的 `tool_calls` 省略了 `id` 或 `arguments` 为空字符串
- **THEN** 网关自动生成稳定合成 `id` 并将参数归一为 `"{}"`，不破坏后续回执配对

#### Scenario: Provider extension extra_content survives multi-turn tool calls
- **WHEN** 上游 OpenAI 兼容接口（如 Gemini 3/4）在 `tool_calls` 或 `assistant` 消息的 `model_extra` 中附带 `extra_content`（例如 `{"google": {"thought_signature": "..."}}`）
- **THEN** 网关将其保留至 `ChatToolCall.extra_content` / `ChatMessage.extra_content`，并在下一轮回传工具回执时原样序列化回请求体，不触发 HTTP 400

### Requirement: Pure async Agent orchestration loop and dangling tool-call reconciliation
系统 SHALL 在 `src/datapilot/agent/` 实现不引入 LangGraph 且严格遵守禁连数据库/数仓/FastAPI 红线的异步 `while` 编排循环，维护分离的 `ChatMessage`（模型对话本）与 `AgentEvent`（`thinking` / `tool_start` / `tool_result` / `final` 播报流）。每次调用模型前 MUST 执行 `reconcile_dangling_tool_calls()`，为历史中缺失配对回执的 `tool_call_id` 补插 `status="interrupted"` 的合成工具回执。

#### Scenario: Dangling tool call is reconciled without dropping sibling results
- **WHEN** 历史 `assistant` 消息并发发起 `call_1` 与 `call_2`，但仅有 `call_1` 的 `role="tool"` 回执
- **THEN** 恢复执行前自动为 `call_2` 补插 `status="interrupted"` 工具回执，`call_1` 成果完整保留且不触发接口 HTTP 400

#### Scenario: Agent package obeys dependency isolation boundaries
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py`
- **THEN** `src/datapilot/agent/` 不含任何 `sqlalchemy`、`psycopg`、`pymysql`、`fastapi`、`starlette`、`datapilot.db` 或 `datapilot.api` 导入

### Requirement: Pure tool-driven Agentic RAG with 4 read-only tools and incremental visibility whitelist
系统 MUST 采用纯工具驱动 Agentic RAG（首轮零固定 Pre-Hook 检索；系统提示词不预置物理表结构，且不硬编码工具名，而是依据本次实际挂载的 `tools` 列表动态渲染可用工具清单，并按 `Policy.mode` 切换查询节奏：`fast` 模式引导 1~2 条精准 SQL，`deep` 模式允许分步下钻归因）。系统提示词 MUST 保持通用粒度约束（区分 `WHERE` 过滤范围与显式 `GROUP BY` 对比维度输出标准长表、不擅自扩日期或拼未请求的 `UNION ALL` 合计行，严禁写入针对单题格式的过拟合补丁），向模型开放首批 4 个只读原子工具：`retrieve_context`、`expand_table`、`find_join_paths`、`run_warehouse_sql`，初始视野白名单（`GuardrailContext`）为空并仅通过检索与翻书增量合并扩充。

#### Scenario: Chitchat or concept query triggers zero warehouse SQL calls
- **WHEN** 用户发送闲聊问候（如“你好”）
- **THEN** 主大脑可直接 0 工具回复，不触发无意义的 `retrieve_context` 或数仓查询

#### Scenario: System prompt dynamically reflects active tools and execution mode
- **WHEN** `build_system_prompt` 传入自定义工具子集或切换 `mode="deep"`
- **THEN** 生成的系统提示词仅列出实际传入的工具（不出现未挂载的硬编码工具名），且 `mode="deep"` 不施加 `fast` 模式的 1~2 条 SQL 限制

#### Scenario: Guessing an unretrieved table is blocked by visibility whitelist
- **WHEN** 模型未调用 `retrieve_context` 或 `expand_table` 便直接调用 `run_warehouse_sql` 查询某张物理表
- **THEN** SQL 护栏因视野白名单（`GuardrailContext`）不包含该表直接拦截并返回 `table_not_in_view`

#### Scenario: Expand table merges full authorized schema into visibility whitelist
- **WHEN** 模型先调用 `retrieve_context` 命中表 A，再调用 `expand_table` 翻阅表 B
- **THEN** 视野白名单（`GuardrailContext`）同时保留表 A 与表 B 的授权列、编码字典、水位线及关联边

### Requirement: Five external hard brakes, tool output truncation, and Level-1 ~60% context pruning
每次调用模型前，编排内核 MUST 校验 5 类外置硬刹车（`FastPolicy`：`max_steps=12`、`max_sql_retries=3`、`max_consecutive_invalid_args=3`、`max_duplicate_tool_calls=2`、`max_tool_errors=5`）；工具回传 MUST 截断至 `<= 40` 行、单格 `<= 200` 字符、总计 `<= 8,000` 字符，且超长宽表参考 SQL（`> 1,200` 字符）MUST 先做头尾保留压缩。有效上下文上限为 `min(model_window, 128_000)`，优先读实测 `usage.prompt_tokens` 并以轻量估算兜底（禁引 `tiktoken`），约 60% 水位时零成本折叠旧工具大输出为索引指针。

#### Scenario: Hard brake stops runaway loops safely
- **WHEN** 同一轮内 `run_warehouse_sql` 累计失败/被拦超过 3 次，或步数达到 `max_steps=12`
- **THEN** 循环立即停止并触发确定性安全兜底回复，不再继续调用模型或数仓

#### Scenario: Oversized wide-column reference SQL preserves head and tail
- **WHEN** 检索返回的复合指标 `reference_sql` 或已认证案例 SQL 超过 `1,200` 字符（如展开 `0..179` 天宽列求和）
- **THEN** 序列化给模型的 SQL 保留起始列模式（如 `_0`）、尾部最大天数列（如 `_179`）与外层 `SELECT` 公式且总长 `<= 1,200` 字符，不挤占同批表/规则/关联元数据预算

#### Scenario: Level-1 pruning folds old large tool outputs while protecting latest summaries
- **WHEN** 上下文水位达到约 60% 有效上限且存在早期大体积工具返回值
- **THEN** 仅将早期已用完的工具输出折叠为单行索引指针，系统提示词、规则口径与最新 `DataObject` 摘要保持完整且不触发额外 LLM 总结调用

### Requirement: Semantics-aware 0-Token numeric grounding gate with zero-query constant rule
交付最终文本前，系统 MUST 运行纯 Python 确定性 0-Token 数字核查：基于本轮全部成功 `DataObject` 按列 `additivity` 构建合法数字池（`non_additive` 禁 `SUM/AVG/占比`，`semi_additive` 禁跨时间 `SUM/占比`，`None` 保守处理；`<= 50` 行两两配对，`> 50` 行 `O(N)` 相邻/首尾/极差配对），兼容千分位、万/亿、百分比与容差并跳过非统计标签、结构计数、运算符紧跟的换算因子与反引号 SQL 公式；脱敏值跳过规则 MUST 要求前置字符加 `>= 3` 个星号，避免与 Markdown 加粗语法冲突。0 次查库时仅放行非统计标签与检索规则/公式常量；首次失败打回自纠 1 次，二次失败确定性降级。

#### Scenario: Non-additive ratio cannot be averaged or summed into the valid pool
- **WHEN** 结果表包含 `additivity="non_additive"` 的 `roi_6` 列（值 `0.40` 与 `0.60`），而模型正文声称“平均 ROI 为 0.50”或“合计 ROI 为 1.00”
- **THEN** 0-Token 核查判定 `0.50` / `1.00` 未溯源并拦截打回自纠

#### Scenario: Markdown bold numbers and formula scaling factors pass without weakening hallucination guard
- **WHEN** 模型正文使用 Markdown 加粗引用实查金额（如 `**$33,586.95**`）并附带口径说明（如“按 5 维键预聚合、`cost_micros / 1000000.0 × 100%` 换算”）与脱敏样例（`138****5678`）
- **THEN** 加粗金额保持完整提取并通过核查，脱敏值与换算因子正常跳过；而同文中若出现未溯源的虚构业务数字（如“共有 99999 个新用户”或不可加比率求和 `1.00`）仍被严格拦截

#### Scenario: Zero-query conceptual reply allows retrieved formula constants but blocks fabricated KPIs
- **WHEN** 本轮未执行任何数仓查询，但检索返回的规则明确包含 `1000000` 与 `target_roi = 1.0`
- **THEN** 正文解释“微元除以 `1000000`、默认 `target_roi=1.0`”可通过核查，而虚构的“昨日总花费 `55,621.74`”被拦截

#### Scenario: Second grounding failure triggers deterministic fallback
- **WHEN** 打回自纠 1 次后正文仍包含未溯源数字
- **THEN** 若本轮无成功 `DataObject` 则强制 Fail-Closed 诚实拒答；若存在成功 `DataObject` 则丢弃幻觉文本并输出精确格式化实查表

### Requirement: Three-layer separated HTTP API and CLI entry points with Fail-Closed RLS defaults
系统 SHALL 保持 `api/`、业务逻辑与数据层三层分离，复用 `api/deps.py` 与 `core/env.py` 多环境配置（`DATAPILOT_ENV`），提供受 `require_admin_auth` 保护的 `POST /api/v1/agent/ask`（返回统一 `{code, message, data, request_id}` 信封与 `X-Request-ID` 响应头）及命令行入口 `uv run datapilot ask`。两者 MUST 默认执行 Fail-Closed 权限（`rls_bypass=False`、`can_view_confidential=False`、`can_view_masked=True`），并支持 `rls_filters`/`--rls`、`rls_bypass`/`--rls-bypass` 与 `reference_date`。

#### Scenario: Unauthenticated or missing-RLS calls fail closed consistently
- **WHEN** `POST /api/v1/agent/ask` 或 `uv run datapilot ask` 在未提供 `rls_filters`/`--rls` 且未显式开启 `rls_bypass`/`--rls-bypass` 时查询受 `project_id` 行权限管控的表
- **THEN** SQL 护栏均按 Fail-Closed 拒绝越权查询并明确提示缺少行权限范围

#### Scenario: Explicit RLS and reference date flow end to end
- **WHEN** 调用方通过 `uv run datapilot ask "..." --rls project_id=1,2,3 --reference-date 2026-12-28` 提问
- **THEN** 请求使用 `project_id in ('1','2','3')` 与 `2026-12-28` 基准日期完成执行并返回结构化回答与 `DataObjectMeta` 清单
