# deep-analysis-hitl-and-self-judge Specification

## Purpose

Provides deep multi-step analysis orchestration (`DeepPolicy`), autonomous human-in-the-loop pause/resume (`ask_user` / `waiting_user` / `cancel-ask`) durable across backend restarts, and a fresh-context Function Calling `Self-Judge` (`submit_judge_verdict`) that audits deep reports against retrieved semantic rules, SQL, and data previews with bounded 1-round revision and fail-open degradation.

## Requirements

### Requirement: DeepPolicy multi-step analysis mode with expanded loop and SQL retry budgets
系统 SHALL 提供深度分析策略 `DeepPolicy`（`mode="deep"`、`max_steps=25`、`max_sql_retries=5`、`max_judge_revisions=1`、`max_judge_revision_steps=5`，其余硬刹车与 `FastPolicy` 一致），并通过尾部轮次上下文注入深度分析引导词支持多步下钻与跨表对比，同时保持 `messages[0]` 静态不变。

#### Scenario: Deep mode expands step and SQL retry ceilings without mutating messages[0]
- **WHEN** 用户在已有极速问数会话的第 2 轮切换 `mode="deep"` 发起深度归因分析
- **THEN** 本轮编排采用 `max_steps=25` 与 `max_sql_retries=5`，在尾部轮次上下文中注入深度分析与可用工具指引，且 `messages[0]` 与第 1 轮逐字一致

#### Scenario: Deep mode hard brakes still stop runaway loops deterministically
- **WHEN** 深度分析回合累计步数达到 `25` 或 SQL 失败超过 `5` 次
- **THEN** 外置硬刹车立即终止循环并走安全兜底交付，不继续消耗数仓或模型调用

### Requirement: Autonomous ask_user pause and restart-proof waiting_user resume
系统 SHALL 仅在 `mode="deep"` 且本轮尚未暂停时挂载 `ask_user` 工具（含 `question`、可选 `outline` 与 `options`），由模型自主决定是否暂停确认（单轮最多暂停 1 次）。触发时 MUST 先执行同批非 `ask_user` 只读工具，再原子保存 `status="waiting_user"` 与 `pending_ask` 并发出 `waiting_user` 事件；用户后续以同 `session_id` 回复（含重启后）时 MUST 将回复注入 `pending_ask.tool_call_id` 回执、清空 `pending_ask` 并禁再挂 `ask_user` 原位续跑。

#### Scenario: Deep mode pauses on ask_user and resumes seamlessly after backend restart
- **WHEN** 深度分析第 1 轮模型调用 `ask_user` 提交 3 点分析大纲与 2 个快捷选项后会话落库为 `waiting_user`，随后重建全新 `AgentRunner` 实例模拟服务重启，同一 `actor` 携带相同 `session_id` 回复确认意见
- **THEN** 暂停期间 `pending_ask.tool_call_id` 不被误判为崩溃中断；恢复后用户回复被注入为配对 `role="tool"` 回执，模型在不再次调用 `ask_user` 的情况下完成剩余分析并产出完整回答

#### Scenario: Clear deep-mode question completes without pausing
- **WHEN** 用户在 `mode="deep"` 下提出维度、指标与时间范围全部明确的多步分析请求
- **THEN** 模型可直接完成取数与报告生成而不强制调用 `ask_user`

#### Scenario: Fast mode never exposes ask_user tool
- **WHEN** 用户或 44 题评测器以 `mode="fast"` 调用 `AgentRunner`
- **THEN** 发送给模型的工具清单不包含 `ask_user`，不会出现半路暂停等待人工回复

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

#### Scenario: Judge builds restart-proof 4-part evidence dossier without main-loop reasoning chain
- **WHEN** 深度分析经 `waiting_user` 重启恢复后完成查数并生成报告草稿，触发 `Self-Judge`
- **THEN** 裁判收到包含语义规则/公式、真实 SQL、前 40 行预览与草稿的干净独立消息列表（不含主大脑中间推理独白），并能从历史工具回执完整还原重启前召回的语义规则

#### Scenario: Judge receives exact value_anchors raw codes without empty strings or duplicates
- **WHEN** 本轮 `retrieve_context` 与 `expand_table` 均返回了 `country_code` 编码锚点 `raw="US", label="美国"`
- **THEN** 两个工具均通过统一 `_serialize_value_anchor` 输出含 `table_ref`/`col`/`raw`/`label` 的字典，裁判卷宗 2 精准提取并去重为 1 条 `raw="US", label="美国"` 锚点，不出现空原值或重复锚点

#### Scenario: Judge format retry recovers malformed arguments and exhausted failures fail open
- **WHEN** `Self-Judge` 首次未调用 `submit_judge_verdict`、输出 `verdict="revise"` 却 `issues=[]`、因 `finish_reason="length"` 截断或参数校验失败，或底层重试全部耗尽抛出 `LlmError`
- **THEN** 参数/未调用异常先执行 1 次纠错重调；若重调成功则正常流转，若全部耗尽则 Fail-Open 保留已过 0-Token 的报告正文与图表，并在 `judge_review` 中记录 `status="degraded"` 与原因供前端明示

### Requirement: Tiered Self-Judge verdict handling with bounded 1-round revision and fail-open fallback
当 `Self-Judge` 返回包含 `severity="high"` 的问题时，系统 MUST 打回主大脑执行至多 **1 轮返工（上限 5 步）**，允许补跑 SQL、以新报告块替换返工前草稿块并重写正文，再经 0-Token 核查通过后交付且不触发二次审稿；仅含 `severity="medium"` 建议时 MUST 不打回而直接以 `status="caveat_only"` 附带审稿提示；无问题时记录 `status="pass"`。

#### Scenario: Self-Judge catches SQL filter omission and triggers bounded 1-round revision with chart replacement
- **WHEN** 深度报告草稿遗漏语义规则要求的 `status='active'` 过滤条件，`Self-Judge` 通过 `submit_judge_verdict` 返回 `verdict="revise"` 与 1 条 `severity="high"` 问题
- **THEN** 主大脑获得最多 5 步的 1 轮返工机会重新执行修正后的 SQL、调用 `render_report_block` 替换旧草稿图表并重写正文，再经 0-Token 核查通过后交付最终报告且不再触发二次审稿，结果中记录 `judge_review.revised=True`

#### Scenario: Medium-only findings attach as caveat without triggering revision round
- **WHEN** `Self-Judge` 仅返回 `severity="medium"` 的补充核查建议（无 `high` 级问题）
- **THEN** 系统不打回主大脑返工，直接交付报告并在 `judge_review` 中以 `status="caveat_only"` 附带审稿建议
