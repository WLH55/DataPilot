# Spec Delta

## MODIFIED Requirements

### Requirement: Explicit cancel-ask recovery for paused sessions
系统 SHALL 提供受 `require_admin_auth` 保护且校验 `actor` 归属的 `POST /api/v1/agent/sessions/{session_id}/cancel-ask` 接口。取消暂停逻辑 MUST 独立于 LLM 客户端配置直接操作 `SessionStore`（即使未配置 `DATAPILOT_LLM_*` 环境变量也 MUST 正常返回 `200 OK` 而非 `503`；若 `session_store` 缺失则显式报错而不静默新建空内存存储）。对处于 `waiting_user` 状态的会话调用时，系统 MUST 将挂起的 `pending_ask.tool_call_id` 闭合为 `status="interrupted"` 合成工具回执、清空 `pending_ask` 并将状态重置为 `active`，确保后续全新提问不触发 HTTP 400。

#### Scenario: Cancelling a paused ask_user works without LLM credentials configured
- **WHEN** 服务未配置 `DATAPILOT_LLM_*` 环境变量，同一 `actor` 对处于 `waiting_user` 状态的会话调用 `POST /api/v1/agent/sessions/{session_id}/cancel-ask`
- **THEN** 接口直接通过 `SessionStore` 闭合 `pending_ask.tool_call_id`、清空 `pending_ask`、将状态恢复为 `active` 并返回 HTTP `200`，不因缺少模型配置而返回 `503`

#### Scenario: Cancelling a paused ask_user closes tool call safely for future turns
- **WHEN** 同一 `actor` 对处于 `waiting_user` 状态的会话调用 `POST /api/v1/agent/sessions/{session_id}/cancel-ask`
- **THEN** 挂起的 `pending_ask.tool_call_id` 被闭合为 `status="interrupted"` 合成工具回执、`pending_ask` 清空、会话状态恢复为 `active`，后续新提问不触发 HTTP 400；其他 `actor` 调用则被拒绝

### Requirement: Fresh-context Function Calling Self-Judge evidence dossier and retry guard
系统 SHALL 仅在 `mode="deep"` 且草稿已通过 0-Token 核查（非 `hard_block` 且执行过查数/语义工具）后，使用全新干净上下文调用 `judge` 角色模型（零主大脑思维链、零查库工具、不传会截断思考模型的小 `max_tokens`），喂入 4 类压缩证据（原题与 `ask_user` 回复、按 `tools.py` 唯一真实序列化字段提取的语义公式/规则/水位线与统一含 `table_ref`/`col`/`raw`/`label` 的编码值锚点、按引用与父对象优先排序且使用翻译态 `display_rows` 的 SQL/列元/预览行、草稿与图表声明），并通过 Function Calling 工具 `submit_judge_verdict` 输出经 Pydantic 校验的结论（含网关 3 次网络重试、跨厂商 `tool_choice` 400/422 降级与 1 次格式纠错重试）。`judge.py` MUST NOT 保留未被 `tools.py` 输出过的假字段别名。

#### Scenario: Judge receives exact value_anchors raw codes without empty strings or duplicates
- **WHEN** 本轮 `retrieve_context` 与 `expand_table` 均返回了 `country_code` 编码锚点 `raw="US", label="美国"`
- **THEN** 两个工具均通过统一 `_serialize_value_anchor` 输出含 `table_ref`/`col`/`raw`/`label` 的字典，裁判卷宗 2 精准提取并去重为 1 条 `raw="US", label="美国"` 锚点，不出现空原值或重复锚点

#### Scenario: Judge format retry recovers malformed arguments and exhausted failures fail open
- **WHEN** `Self-Judge` 首次未调用 `submit_judge_verdict`、输出 `verdict="revise"` 却 `issues=[]`、因 `finish_reason="length"` 截断或参数校验失败，或底层重试全部耗尽抛出 `LlmError`
- **THEN** 参数/未调用异常先执行 1 次纠错重调；若重调成功则正常流转，若全部耗尽则 Fail-Open 保留已过 0-Token 的报告正文与图表，并在 `judge_review` 中记录 `status="degraded"` 与原因供前端明示
