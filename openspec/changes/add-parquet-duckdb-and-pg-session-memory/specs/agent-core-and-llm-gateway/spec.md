# Spec Delta

## ADDED Requirements

### Requirement: Fifth read-only tool run_duckdb_sql within single-domain scope and shared retry budget
系统 SHALL 向模型开放第 5 个只读原子工具 `run_duckdb_sql`，支持在同一业务域会话内对已落盘的有效 `DataObject`（包括双事实表预聚合结果或同域多数据源结果）执行瞬时 DuckDB 关联、透视、排序与衍生计算。工具提示词由动态工具注册表自动渲染；`run_duckdb_sql` 的护栏拦截与执行失败 MUST 与 `run_warehouse_sql` 共用 `max_sql_retries=3` 硬刹车预算。

#### Scenario: Agent joins two warehouse DataObjects via run_duckdb_sql and reuses output
- **WHEN** 模型在单业务域会话内先后经 `run_warehouse_sql` 产出 `obj_1` 与 `obj_2`，再调用 `run_duckdb_sql` 关联计算产出 `obj_3`
- **THEN** `obj_3` 落盘为不可变 Parquet、记录 `parent_obj_ids=("obj_1", "obj_2")`，并在同会话后续追问中可直接被复用

#### Scenario: Truncated upstream object or DuckDB guardrail error shares SQL retry budget
- **WHEN** 模型在 `run_duckdb_sql` 中引用 `is_truncated=True` 的上游对象或触发可加性护栏拦截
- **THEN** 拦截结果计入 `sql_failures`，与 `run_warehouse_sql` 失败共用 `max_sql_retries=3` 刹车上限

## MODIFIED Requirements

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
