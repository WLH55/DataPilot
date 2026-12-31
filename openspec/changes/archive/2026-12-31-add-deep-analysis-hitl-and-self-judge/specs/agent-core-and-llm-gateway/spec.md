# Spec Delta

## MODIFIED Requirements

### Requirement: Lightweight cross-phase core contracts within strict import whitelist
系统 SHALL 在 `src/datapilot/core/` 提供零重型外部依赖的跨期共享契约（`Additivity`、`ColumnSourceKind`、`ColumnValueType`、`ColumnSemanticRole`、`GuardrailLane`、`ColumnDisplayMeta`、`DataObjectMeta`、`ChartSpec`、`ReportBlock`、`PendingAsk`、`JudgeIssue`、`JudgeReview`、`ChatMessage`、`AgentEvent`、`SessionState`、`SessionTurnRecord`、`SessionDetail` 与 `SessionStore` 协议），且严格满足 `core/` 导入白名单（仅允许标准库、`pydantic`、`pydantic_settings`、`cryptography` 与 `datapilot.core.*`）。其中 `AgentEventKind` 扩展支持 `waiting_user`、`judge_start` 与 `judge_result`，`SessionState` 与 `SessionDetail` 向后兼容扩展 `pending_ask`，`SessionTurnRecord` 向后兼容扩展 `judge_review`。既有下游路径 MUST 保持兼容再导出。

#### Scenario: Core contracts pass architecture whitelist guard
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py`
- **THEN** `src/datapilot/core/` 零违规通过导入白名单校验，且 `PendingAsk`、`JudgeReview`、`ChartSpec`、`ReportBlock`、`DataObjectMeta`、`AgentEvent` 与 `SessionStore` 可被各层直接引用

#### Scenario: Existing guardrails imports remain backward compatible
- **WHEN** 既有模块从 `datapilot.data.guardrails.models` 导入 `ColumnDisplayMeta`、`ColumnSourceKind` 或 `GuardrailLane`
- **THEN** 导入正常成功且指向与 `datapilot.core` 相同的类型定义

#### Scenario: Extended contracts remain backward compatible with legacy JSONB records
- **WHEN** 反序列化 Spec B/C 遗留的旧 `columns_meta`、`agent_sessions` 或 `agent_turns` 记录（不含 `pending_ask` 或 `judge_review`）
- **THEN** 新增字段自动回落默认空值（`None` / `()` / `{}`），不破坏历史会话与历史报告读取

### Requirement: Unified OpenAI-compatible chat gateway and role-based routing
系统 SHALL 在 `src/datapilot/llm/` 基于已安装的 `AsyncOpenAI` 提供统一对话模型网关与环境变量驱动的角色路由（主模型环境变量 `DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_API_KEY`、`DATAPILOT_LLM_MODEL` 默认承担 `reasoning` 角色；可选 `DATAPILOT_LLM_FAST_*` 与 `DATAPILOT_LLM_JUDGE_*` 未配置时自动回落主模型），提供支持可选 `tool_choice` 参数（`auto` / `none` / `required` 或指定函数对象，默认 `auto`）的 `complete()` 接口并预留 `stream()` 接口，且不新增第三方重试或分词依赖。

#### Scenario: Optional sub-roles fall back to main model automatically
- **WHEN** 仅配置主模型 `DATAPILOT_LLM_*` 而未配置 `DATAPILOT_LLM_FAST_*` 或 `DATAPILOT_LLM_JUDGE_*`
- **THEN** 请求 `fast` 与 `judge` 角色均自动路由至主模型客户端，不报错中断

#### Scenario: Partial role configuration fails fast
- **WHEN** 某个角色仅配置了 `BASE_URL` 而缺失 `API_KEY` 或 `MODEL`
- **THEN** 启动加载配置时立即抛出 `ConfigurationError` 并指明缺失的环境变量名

#### Scenario: Optional tool_choice forwards explicit Function Calling constraint cleanly
- **WHEN** 调用 `ModelRouter.complete("judge", messages, tools=..., tool_choice={"type": "function", "function": {"name": "submit_judge_verdict"}})`
- **THEN** 网关将该 `tool_choice` 透传至上游请求体；未传 `tool_choice` 且 `tools` 非空时保持默认 `"auto"`

### Requirement: Explicit visualization mode gating and isolated render_report_block budget
`AgentRunner` MUST 支持正交的 `mode: Literal["fast", "deep"] = "fast"` 与 `enable_visualization: bool = False` 控制。当 `enable_visualization=False`（如 44 题离线/实库评测 `evals/runner.py`）时，编排内核 MUST NOT 向模型挂载 `render_report_block` 工具；当 `enable_visualization=True`（交互式工作台两模式默认行为）时，动态挂载 `render_report_block` 并由模型自主判断是否调用（闲聊与单值查数不强求画图），其校验报错计入 `max_tool_errors=5` 且 MUST NOT 扣减 SQL 重试预算；`mode="fast"` 下 `enable_visualization=True` 时步数上限放宽至 `14`，`mode="deep"` 下采用 `DeepPolicy`（`max_steps=25`、`max_sql_retries=5`）。

#### Scenario: 44-case eval keeps mode="fast" and enable_visualization=False cleanly isolated
- **WHEN** 运行 `evals/runner.py` 或以默认 `enable_visualization=False, mode="fast"` 调用 `AgentRunner`
- **THEN** 发送给模型的工具清单不包含 `render_report_block` 与 `ask_user`，不触发 `Self-Judge`，步数上限保持 `12`

#### Scenario: Visualization mode isolates chart validation errors across fast and deep modes
- **WHEN** 以 `enable_visualization=True` 运行极速问数或深度分析，且 `render_report_block` 因图表资格矩阵违规被打回 2 次
- **THEN** 2 次报错仅计入 `tool_errors` 而不增加 `sql_failures`，且极速模式允许最多 `14` 步、深度模式允许最多 `25` 步完成自纠与交付

### Requirement: Static system prompt prefix and trailing active DataObject manifest for Prompt Cache
编排内核 MUST 保持 `messages[0]` 系统提示词在多轮对话全生命周期内完全静态不可变，严禁在每轮产出新 `DataObject` 或同会话切换 `fast <-> deep` 模式时改写 `messages[0]`。动态活跃 `DataObject` 清单、权限漂移提示、当前轮模式（极速/深度）、自主画图克制约束与 `ask_user` 指引 MUST 统一附着于尾部轮次上下文消息注入模型；同时 `_is_real_user_turn()` MUST 识别跳过合成轮次上下文、数字核查纠错提示与 `Self-Judge` 返工指令消息，确保 Level-2 80% 滚动摘要压缩仍精确保留尾部最近 2 个真实用户回合。

#### Scenario: Multi-turn queries switching fast to deep leave messages[0] byte-identical
- **WHEN** 同一会话在第 1 轮以 `mode="fast"` 产出 `obj_1`，第 2 轮切换为 `mode="deep"` 发起深度分析
- **THEN** `messages[0].content` 与第 1 轮完全逐字一致，而模型在尾部上下文中能清晰读取 `obj_1` 清单与深度模式指引

#### Scenario: Synthetic judge revision and turn-context messages do not skew Level-2 keep_recent_turns boundary
- **WHEN** 多轮深度会话包含尾部轮次上下文与 `Self-Judge` 返工指令并触发 Level-2 80% 摘要压缩（`keep_recent_turns=2`）
- **THEN** `_is_real_user_turn()` 排除所有合成提示消息，尾部精确保留最近 2 个真实用户提问回合及对应完整工具调用对
