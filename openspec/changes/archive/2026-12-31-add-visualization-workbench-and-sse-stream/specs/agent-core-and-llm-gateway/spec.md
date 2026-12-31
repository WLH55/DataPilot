# Spec Delta

## MODIFIED Requirements

### Requirement: Lightweight cross-phase core contracts within strict import whitelist
系统 SHALL 在 `src/datapilot/core/` 提供零重型外部依赖的跨期共享契约（`Additivity`、`ColumnSourceKind`、`ColumnValueType`、`ColumnSemanticRole`、`GuardrailLane`、`ColumnDisplayMeta`、`DataObjectMeta`、`ChartSpec`、`ReportBlock`、`ChatMessage`、`AgentEvent` 与 `SessionStore` 协议），且严格满足 `core/` 导入白名单（仅允许标准库、`pydantic`、`pydantic_settings`、`cryptography` 与 `datapilot.core.*`）。其中 `ColumnDisplayMeta` 向后兼容扩展 `value_type` 与 `semantic_role`，`AgentEventKind` 扩展 `report_block` 与 `error`，`SessionTurnRecord` 扩展 `report_blocks` 与 `frozen_objects`。既有下游路径 MUST 保持兼容再导出。

#### Scenario: Core contracts pass architecture whitelist guard
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py`
- **THEN** `src/datapilot/core/` 零违规通过导入白名单校验，且 `DataObjectMeta`、`ChartSpec`、`ReportBlock`、`ChatMessage`、`AgentEvent`、`SessionStore` 与 `ColumnDisplayMeta` 可被各层直接引用

#### Scenario: Existing guardrails imports remain backward compatible
- **WHEN** 既有模块从 `datapilot.data.guardrails.models` 导入 `ColumnDisplayMeta`、`ColumnSourceKind` 或 `GuardrailLane`
- **THEN** 导入正常成功且指向与 `datapilot.core` 相同的类型定义

#### Scenario: Extended ColumnDisplayMeta and SessionTurnRecord remain backward compatible
- **WHEN** 反序列化 Spec B 遗留的旧 `columns_meta` JSONB 或旧 `agent_turns` 记录（不含 `value_type`、`semantic_role`、`report_blocks`、`frozen_objects`）
- **THEN** 新增字段自动回落默认空值（`None` / `()` / `{}`），不破坏历史数据读取

## ADDED Requirements

### Requirement: Explicit visualization mode gating and isolated render_report_block budget
`AgentRunner` 与 `FastPolicy` MUST 支持显式开关 `enable_visualization: bool = False`。当 `enable_visualization=False`（默认快问快答与 44 题离线/实库评测）时，编排内核 MUST NOT 向模型挂载 `render_report_block` 工具；当 `enable_visualization=True` 时，动态挂载 `render_report_block`，其校验报错计入 `max_tool_errors=5` 且 MUST NOT 扣减 `max_sql_retries=3`，同时该模式下步数硬刹车上限由 `12` 放宽至 `14`。

#### Scenario: Default mode and 44-case eval omit render_report_block completely
- **WHEN** 以默认 `enable_visualization=False` 调用 `AgentRunner` 或运行 `evals/runner.py`
- **THEN** 发送给模型的工具清单与系统提示词均不包含 `render_report_block`，步数上限保持 `12`

#### Scenario: Visualization mode isolates chart validation errors and allows 14 steps
- **WHEN** 以 `enable_visualization=True` 运行问数，且 `render_report_block` 因图表资格矩阵违规被打回 2 次
- **THEN** 2 次报错计入 `tool_errors` 而不增加 `sql_failures`，且允许循环在最多 `14` 步内完成自纠与交付

### Requirement: Static system prompt prefix and trailing active DataObject manifest for Prompt Cache
编排内核 MUST 保持 `messages[0]` 系统提示词在多轮对话全生命周期内完全静态不可变，严禁在每轮产出新 `DataObject` 时改写 `messages[0]`。动态活跃 `DataObject` 清单与权限漂移提示 MUST 改为附着于尾部轮次上下文消息注入模型，并同步更新 `_is_real_user_turn()` 识别跳过该合成附着消息，确保 Level-2 80% 滚动摘要压缩仍精确保留尾部最近 2 个真实用户回合。

#### Scenario: Multi-turn queries leave messages[0] byte-identical across turns
- **WHEN** 同一会话在第 1 轮产出 `obj_1`、第 2 轮产出 `obj_2` 并准备发起第 3 轮模型调用
- **THEN** `messages[0].content` 与第 1 轮初始值完全逐字一致，而模型在尾部上下文中仍能看到 `obj_1` 与 `obj_2` 的完整清单

#### Scenario: Trailing manifest message does not skew Level-2 keep_recent_turns boundary
- **WHEN** 多轮会话包含多条尾部活跃对象清单附着消息并触发 Level-2 80% 摘要压缩（`keep_recent_turns=2`）
- **THEN** `_is_real_user_turn()` 排除合成清单消息，尾部精确保留最近 2 个真实用户提问回合及对应完整工具调用对
