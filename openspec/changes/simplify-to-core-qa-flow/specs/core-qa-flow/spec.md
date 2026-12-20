## ADDED Requirements

### Requirement: 端到端主链路作为系统验收契约
系统 SHALL 以下列唯一主链路作为功能验收基线，任何改动 MUST NOT 破坏它：已登录用户提交自然语言问题 → `retrieve_context` 检索授权范围内的语义资产 → `PromptComposer` 拼接上下文 → 大模型生成 SQL → `DataExecutor` 经 AST 护栏改写并只读执行 → 结果落不可变 Parquet 并登记 `DataObjectMeta` → 大模型基于预览数据撰写结论并通过 `render_report_block` 产出经校验的 `ChartSpec` → 0-Token 数字溯源核查 → SSE 推送 `sql_executed`、`chart_block`、`final_report`、`turn_saved` 事件 → 前端渲染图表与 Markdown 结论（同时将步骤级 Span 耗时写入 `audit_traces.spans_json`）。

#### Scenario: 离线 Fake 边界下主链路一次跑通
- **WHEN** 在离线单元测试中注入脚本化 Fake LLM（依次返回 `retrieve_context`、`run_warehouse_sql`、`render_report_block` 工具调用与最终结论）、内存 Fake `WarehouseAdapter` 与 Fake 语义检索，并通过 `POST /api/v1/chat/stream` 提问
- **THEN** SSE 依次产出 `sql_executed`（含 `raw_sql`、`executed_sql`、`rls_applied`、`obj_id`、`row_count`）、`chart_block`（通过 `ChartSpec` 校验）、`final_report`（数字均可溯源）与 `turn_saved`，且该轮写入 `chat_turns` 与包含非空步骤耗时明细的 `audit_traces.spans_json`

#### Scenario: 实库环境下主链路一次跑通
- **WHEN** 在带 `@pytest.mark.integration` 的测试中连接真实 PostgreSQL 17 与测试数仓（Doris 或 MySQL），已导入语义资产并配置可用模型，向工作台提问一个单表聚合问题
- **THEN** 返回的 SQL 经过 RLS 改写后成功执行，Parquet 数据可通过对象数据接口读回，图表与结论成功产出，且 `audit_traces.spans_json` 记录了检索、LLM 与数仓步骤耗时

### Requirement: 护栏或执行失败时的有限次自我修正与三道刹车
主链路 SHALL 将可恢复的护栏拦截与执行错误回传给大模型以改写 SQL，但 MUST 在触达三道硬刹车任一上限时终止并给出诚实说明：`max_steps=15`（总步数）、`max_sql_retries=3`（连续 SQL 错误上限，成功即清零）、`max_consecutive_repeats=2`（连续完全相同的工具调用上限）；越权、禁查列等终态错误 MUST 立即拒答，不再重试。

#### Scenario: 分区缺失被拦截后模型补齐条件重试成功
- **WHEN** 大模型首次生成的 SQL 因缺少分区条件被护栏以可恢复错误拦截，第二次补齐分区条件
- **THEN** 第二次 SQL 执行成功，本轮继续产出图表与结论，且两次尝试均写入 `sql_audit_logs`

#### Scenario: 连续相同参数重复调用触发第三道刹车
- **WHEN** 大模型连续 3 次以完全相同的参数调用同一工具
- **THEN** 主链路在第 3 次调用时立即触发刹车终止，不再继续空耗步数或 Token

#### Scenario: 访问禁查列直接拒答
- **WHEN** 大模型生成的 SQL 引用当前用户的 PII 禁查列
- **THEN** 本轮立即以 `Fail-Closed` 拒答结束，不进行任何改写重试
