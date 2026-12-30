# agent-core-and-llm-gateway Specification

## Purpose

Defines the zero-framework core contracts, OpenAI-compatible multi-role LLM gateway, pure business-agnostic Agent async orchestration loop with incremental visibility whitelisting and semantics-aware 0-Token numeric grounding, and three-layer thin API/CLI entry points for DataPilot Spec A.

## Requirements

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

### Requirement: Fifth read-only tool run_duckdb_sql within single-domain scope and shared retry budget
系统 SHALL 向模型开放第 5 个只读原子工具 `run_duckdb_sql`，支持在同一业务域会话内对已落盘的有效 `DataObject`（包括双事实表预聚合结果或同域多数据源结果）执行瞬时 DuckDB 关联、透视、排序与衍生计算。工具提示词由动态工具注册表自动渲染；`run_duckdb_sql` 的护栏拦截与执行失败 MUST 与 `run_warehouse_sql` 共用 `max_sql_retries=3` 硬刹车预算。

#### Scenario: Agent joins two warehouse DataObjects via run_duckdb_sql and reuses output
- **WHEN** 模型在单业务域会话内先后经 `run_warehouse_sql` 产出 `obj_1` 与 `obj_2`，再调用 `run_duckdb_sql` 关联计算产出 `obj_3`
- **THEN** `obj_3` 落盘为不可变 Parquet、记录 `parent_obj_ids=("obj_1", "obj_2")`，并在同会话后续追问中可直接被复用

#### Scenario: Truncated upstream object or DuckDB guardrail error shares SQL retry budget
- **WHEN** 模型在 `run_duckdb_sql` 中引用 `is_truncated=True` 的上游对象或触发可加性护栏拦截
- **THEN** 拦截结果计入 `sql_failures`，与 `run_warehouse_sql` 失败共用 `max_sql_retries=3` 刹车上限

### Requirement: Five external hard brakes, tool output truncation, and Level-1 ~60% context pruning
每次调用模型前，编排内核 MUST 校验 5 类外置硬刹车（`FastPolicy`：`max_steps=12`、`max_sql_retries=3`、`max_consecutive_invalid_args=3`、`max_duplicate_tool_calls=2`、`max_tool_errors=5`）；单条工具回传 MUST 截断至 `<= 40` 行、单格 `<= 200` 字符、总计 `<= 20,000` 字符，超长参考 SQL（`> 3,000` 字符）先做语义折叠再按词边界兜底。有效上下文上限尊重 `DATAPILOT_LLM_CONTEXT_WINDOW`（默认 `128,000`），于 ~60% 折叠旧工具输出时同时保护最新 `run_warehouse_sql` 与 `run_duckdb_sql` 摘要。

#### Scenario: Hard brake stops runaway loops safely
- **WHEN** 同一轮内 `run_warehouse_sql` 与 `run_duckdb_sql` 累计失败/被拦超过 3 次，或步数达到 `max_steps=12`
- **THEN** 循环立即停止并触发确定性安全兜底回复，不再继续调用模型或数仓

#### Scenario: Oversized wide-column reference SQL preserves head and tail
- **WHEN** 检索返回的复合指标 `reference_sql` 或已认证案例 SQL 超过 `3,000` 字符（如展开 `0..179` 天宽列求和）
- **THEN** 序列化给模型的 SQL 优先将连续递增宽列加法链折叠为可读索引区间注释（同时完整保留 `0..6` 等短链、起始 `_0/_1`、尾部 `_179` 与外层 `SELECT` 公式），总长 `<= 3,000` 字符且不截断标识符

#### Scenario: Level-1 pruning folds old large tool outputs while protecting latest summaries
- **WHEN** 上下文水位达到约 60% 有效上限且存在早期大体积工具返回值
- **THEN** 仅将早期已用完的工具输出折叠为单行索引指针，系统提示词、规则口径与最新 `DataObject` 摘要保持完整且不触发额外 LLM 总结调用

#### Scenario: Level-1 pruning protects latest warehouse and DuckDB summaries alike
- **WHEN** 上下文水位达到约 60% 有效上限且最新产出的数据对象来自 `run_duckdb_sql`
- **THEN** 早期已用完的大体积工具输出被折叠为单行指针，而系统提示词、规则口径及最新 `run_duckdb_sql` 摘要保持完整

### Requirement: Semantics-aware 0-Token numeric grounding gate with zero-query constant rule
交付最终文本前，系统 MUST 运行纯 Python 分级 0-Token 数字核查：纳入本轮及本会话所有有效历史 `DataObject` 按列 `additivity` 构建合法池与不可加毒丸黑名单，跳过非统计标签、短日期、脱敏值、结构计数、换算因子与孤立小整数。未命中分 `hard_block`（0 次有效对象虚构高危数或毒丸）与 `soft_warn`；首次自纠 1 次，二次 `hard_block` 降级、`soft_warn` 附核对表，降级与附表 MUST 展示本轮所有非空最终成果表（过滤空表及已被本轮 DuckDB 消费的中间父表）。

#### Scenario: Non-additive ratio cannot be averaged or summed into the valid pool
- **WHEN** 结果表包含 `additivity="non_additive"` 的 `roi_6` 列（值 `0.40` 与 `0.60`），而模型正文声称“平均 ROI 为 0.50”或“合计 ROI 为 1.00”
- **THEN** 0-Token 核查将其判为 `hard_block` 并拦截打回自纠

#### Scenario: Markdown bold numbers, short dates, and formula scaling factors pass cleanly
- **WHEN** 模型正文使用 Markdown 加粗引用实查金额（如 `**$33,586.95**`）、不带年份短日期（`06-15` / `06/16`）、孤立小整数（如“2 个异常日”）、换算因子（`cost_micros / 1000000.0 × 100%`）与脱敏样例（`138****5678`）
- **THEN** 正文完整通过核查不误拦；同文中若出现未溯源高危业务数或不可加比率求和 `1.00` 仍被严格检出

#### Scenario: Multi-turn follow-up without new SQL grounds against valid historical DataObjects
- **WHEN** 第 1 轮查出有效 `obj_1`（花费 `50,000`，美区占比 `60%`），第 2 轮用户追问解释美区表现且 AI 无需重查 SQL 直接引用 `50,000` 与 `60%`
- **THEN** 0-Token 核查自动载入本会话有效历史 `obj_1` 数字池，回复正常通过不误判为 0 查询编数

#### Scenario: Fallback and soft-warn render all non-empty leaf tables of current turn
- **WHEN** 本轮独立查出 `obj_1`（10 行国家明细）与 `obj_2`（1 行总计）触发降级；或 `obj_1`、`obj_2` 经 DuckDB 合并为 `obj_3` 触发降级
- **THEN** 前者同时展示 `obj_1` 与 `obj_2` 避免隐藏主表；后者过滤已消费中间父表仅展示最终成果 `obj_3`

#### Scenario: Zero-query conceptual reply allows retrieved formula constants but blocks fabricated KPIs
- **WHEN** 会话内无任何有效数据对象，但检索返回的规则明确包含 `1000000` 与 `target_roi = 1.0`
- **THEN** 正文解释“微元除以 `1000000`、默认 `target_roi=1.0`”可通过核查，而虚构的“昨日总花费 `55,621.74`”触发 `hard_block` 拦截

#### Scenario: Second grounding failure applies tiered fallback vs soft annotation
- **WHEN** 打回自纠 1 次后正文仍未通过核查
- **THEN** 若为 `hard_block`（0 次查库编数或不可加列误算）则丢弃幻觉文案并输出 Fail-Closed 拒答或精确表；若为有实查表的 `soft_warn` 则保留分析正文并在末尾附加温和核对提示与本轮精确结果表

### Requirement: Three-layer separated HTTP API and CLI entry points with Fail-Closed RLS defaults
系统 SHALL 保持三层分离，复用 `api/deps.py` 与 `core/env.py`，将 PG `SessionStore` 与 `actor` 归属校验接入 `POST /api/v1/agent/ask` 与 `uv run datapilot ask --session-id`，并新增受 `require_admin_auth` 保护的只读接口 `GET /api/v1/agent/sessions/{session_id}`（返回统一 `{code, message, data, request_id}` 信封，含会话元信息、无损 `turns` 与 `data_objects` 血缘清单）。所有入口 MUST 默认 Fail-Closed 权限。

#### Scenario: Unauthenticated or missing-RLS calls fail closed consistently
- **WHEN** `POST /api/v1/agent/ask` 或 `uv run datapilot ask` 在未提供 `rls_filters`/`--rls` 且未显式开启 `rls_bypass`/`--rls-bypass` 时查询受 `project_id` 行权限管控的表
- **THEN** SQL 护栏均按 Fail-Closed 拒绝越权查询并明确提示缺少行权限范围

#### Scenario: Explicit RLS and reference date flow end to end
- **WHEN** 调用方通过 `uv run datapilot ask "..." --rls project_id=1,2,3 --reference-date 2026-12-28` 提问
- **THEN** 请求使用 `project_id in ('1','2','3')` 与 `2026-12-28` 基准日期完成执行并返回结构化回答与 `DataObjectMeta` 清单

#### Scenario: Read-only session inspection endpoint returns lossless turns and object lineage
- **WHEN** 同一 `actor` 在两轮问数后调用 `GET /api/v1/agent/sessions/{session_id}`
- **THEN** 接口返回 HTTP `200` 统一信封，包含两轮完整原始 `turns` 与所有 `data_objects` 的 `obj_id`、`parent_obj_ids`、`is_truncated` 及失效状态；不同 `actor` 访问时返回拒绝错误
