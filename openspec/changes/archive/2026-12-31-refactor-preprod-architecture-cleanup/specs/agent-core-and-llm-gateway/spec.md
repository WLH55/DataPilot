# Spec Delta

## REMOVED Requirements

### Requirement: Lightweight cross-phase core contracts within strict import whitelist
**Reason**: Pre-production cleanup removes transitional downstream backward-compatibility re-export shims and redundant `SessionState.pending_tool_call_id`, replacing them with direct `datapilot.core` imports and non-null `ColumnDisplayMeta` defaults.
**Migration**: Import shared contracts directly from `datapilot.core` (`ColumnDisplayMeta`, `DataObjectMeta`, `Additivity`, `SHANGHAI_TZ`, `SessionStore`) and read pause call identity from `SessionState.pending_ask.tool_call_id`.

## ADDED Requirements

### Requirement: Single-source core contracts with non-null display metadata and complete SessionStore protocol
系统 SHALL 在 `src/datapilot/core/` 提供符合导入白名单的跨期共享契约与完整 `SessionStore` 协议。下游 MUST 直接从 `datapilot.core` 导入、不保留再导出；`ColumnDisplayMeta.value_type`（默认 `"categorical"`）与 `semantic_role`（默认 `"dimension"`）MUST 非空（反序列化对 `null` 安全回落默认、对非法值抛 `ValueError`）；`SessionState` 仅以 `pending_ask` 为暂停事实源，`judge_review`/`pending_ask` MUST 强类型化。

#### Scenario: Core contracts pass architecture whitelist guard with strong non-null display metadata
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py` 并构造 `ColumnDisplayMeta`
- **THEN** `src/datapilot/core/` 零违规通过导入白名单校验，`ColumnDisplayMeta.value_type` 与 `semantic_role` 始终为非空合法枚举值，`SessionState` 不再暴露 `pending_tool_call_id`

#### Scenario: Downstream modules import shared contracts directly from core without re-export shims
- **WHEN** 检查 `datapilot.data.guardrails.models`、`datapilot.data.parquet_store`、`datapilot.agent.policy` 与 `datapilot.memory.session_store`
- **THEN** 不再保留历史兼容再导出符号，且全仓无重复定义的 `Additivity`、`SHANGHAI_TZ`、`EMBEDDING_DIMENSIONS` 或 `SESSION_ID_RE`

## MODIFIED Requirements

### Requirement: Unified OpenAI-compatible chat gateway and role-based routing
系统 SHALL 在 `src/datapilot/llm/` 基于已安装的 `AsyncOpenAI` 提供统一对话模型网关与环境变量驱动的角色路由（主模型环境变量 `DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_API_KEY`、`DATAPILOT_LLM_MODEL` 默认承担 `reasoning` 角色；可选 `DATAPILOT_LLM_FAST_*` 与 `DATAPILOT_LLM_JUDGE_*` 未配置时自动回落主模型），提供支持可选 `tool_choice` 的 `complete()` 接口，不保留未实现的 token 级 `stream()` 占位桩，且不新增第三方重试或分词依赖。

#### Scenario: Optional sub-roles fall back to main model automatically
- **WHEN** 仅配置主模型 `DATAPILOT_LLM_*` 而未配置 `DATAPILOT_LLM_FAST_*` 或 `DATAPILOT_LLM_JUDGE_*`
- **THEN** 请求 `fast` 与 `judge` 角色均自动路由至主模型客户端，不报错中断

#### Scenario: Partial role configuration fails fast
- **WHEN** 某个角色仅配置了 `BASE_URL` 而缺失 `API_KEY` 或 `MODEL`
- **THEN** 启动加载配置时立即抛出 `ConfigurationError` 并指明缺失的环境变量名

#### Scenario: ChatClient contract contains only active complete interface without dead stream stubs
- **WHEN** 实现或检查 `ChatClient`、`OpenAIChatClient` 与 `ModelRouter`
- **THEN** 仅提供 `complete()` 与 `aclose()`，不包含抛出 `NotImplementedError` 的 `stream()` 占位方法或未使用的 `ChatStreamChunk`

### Requirement: Pure tool-driven Agentic RAG with 4 read-only tools and incremental visibility whitelist
系统 MUST 采用纯工具驱动 Agentic RAG（首轮零固定 Pre-Hook 检索；系统提示词 `build_system_prompt` 不预置物理表结构、不硬编码工具名，且保持快/深模式中立以确保 `messages[0]` 跨轮次与同会话切模式时逐字节不变；快/深节奏指导统一由每轮尾部 `build_turn_context_message()` 按当轮 `mode` 注入）。系统提示词 MUST 保持通用粒度约束（区分 `WHERE` 过滤范围与显式 `GROUP BY` 对比维度输出标准长表、不擅自扩日期或拼未请求的 `UNION ALL` 合计行，严禁写入针对单题格式的过拟合补丁），向模型开放只读原子工具：`retrieve_context`、`expand_table`、`find_join_paths`、`run_warehouse_sql`，初始视野白名单（`GuardrailContext`）为空并仅通过检索与翻书增量合并扩充。策略体系 MUST 以 `HarnessPolicy` 为基类派生 `FastPolicy` 与 `DeepPolicy`（移除冗余别名及无生产调用的 `AgentRunner(..., policy=...)`、`build_agent_runner(..., policy=..., max_sql_rows=...)` 构造参数，本轮策略唯一由 `mode` 与 `enable_visualization` 决定），并在 `AgentRunner` 与 `DuckDbExecutor` 两端严格校验非空 `access_scope_hash` 相等后才允许复用历史数据对象。

#### Scenario: Chitchat or concept query triggers zero warehouse SQL calls
- **WHEN** 用户发送闲聊问候（如“你好”）
- **THEN** 主大脑可直接 0 工具回复，不触发无意义的 `retrieve_context` 或数仓查询

#### Scenario: System prompt dynamically reflects active tools and execution mode
- **WHEN** `build_system_prompt` 传入自定义工具子集，且会话先后或首轮以 `mode="fast"` 与 `mode="deep"` 执行
- **THEN** `messages[0]` 仅列出实际传入工具且保持模式中立、跨轮逐字节不变，绝不向深度分析下发矛盾的“1~2 条 SQL”限制；当前轮次快/深节奏统一由尾部轮次上下文注入

#### Scenario: Guessing an unretrieved table is blocked by visibility whitelist
- **WHEN** 模型未调用 `retrieve_context` 或 `expand_table` 便直接调用 `run_warehouse_sql` 查询某张物理表
- **THEN** SQL 护栏因视野白名单（`GuardrailContext`）不包含该表直接拦截并返回 `table_not_in_view`

#### Scenario: Expand table merges full authorized schema into visibility whitelist
- **WHEN** 模型先调用 `retrieve_context` 命中表 A，再调用 `expand_table` 翻阅表 B
- **THEN** 视野白名单（`GuardrailContext`）同时保留表 A 与表 B 的授权列、编码字典、水位线及关联边

#### Scenario: Historical DataObject reuse strictly requires matching access_scope_hash
- **WHEN** 历史会话中存在 `access_scope_hash` 为空或与当前请求指纹不相等的 `DataObjectMeta`
- **THEN** `AgentRunner` 拒绝将其纳入可复用历史对象列表，且 `DuckDbExecutor` 在被直接查询时同样以 `duckdb_access_scope_mismatch` 默认拒绝，绝不放行无指纹对象
