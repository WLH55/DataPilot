# Design

## Context

当前仓库已完成 Layer 1 语义层、Layer 2 SQL 五道护栏与 `SafeQueryExecutor`、14 表 ~189 万行 MySQL 测试数仓以及严格隔离的 44 题评测集；动机与范围见 [proposal.md](./proposal.md)。设计必须满足以下既有硬约束：
- `tests/unit/test_architecture_boundaries.py` 强制 `src/datapilot/core/` 仅依赖标准库、`pydantic`、`pydantic_settings`、`cryptography` 与 `datapilot.core.*`；
- `src/datapilot/agent/` 严禁导入 `sqlalchemy`、`psycopg`、`pymysql`、`aiomysql`、`fastapi`、`starlette`、`datapilot.db` 与 `datapilot.api`；
- `src/datapilot/data/guardrails/` 严禁出现引擎分支或导入适配器；
- `pyproject.toml` 已安装 `openai`、`sqlglot[c]`、`fastapi`、`pydantic`、`pydantic-settings`，本次不引入任何新的第三方依赖。

## Goals / Non-Goals

**Goals:**
- 以最小透明代码落地 Spec A 问数闭环（Fast Path 异步循环 + 4 只读原子工具 + 语义感知 0-Token 核查 + 44 题实库跑分器）。
- 建立严格的三层分离架构（接口层 / 业务层 / 数据层），复用 `api/deps.py` 共享装配服务，零临时散文件。
- 预留极薄的 `core/` 契约（`DataObjectMeta`、`ChatMessage`、`AgentEvent`、`SessionStore`），确保 Spec B/C/D 零返工叠加。

**Non-Goals:**
- Spec B（Parquet 外置、瞬时 `:memory:` DuckDB、空结果三级探针、PG 多轮持久化、~80% 第 2 级摘要压缩）；
- Spec C（`ChartSpec`、`skills/`、SSE 流式接口 `/ask/stream`、Web 双栏工作台）；
- Spec D（`DeepPolicy`、`ask_user`/`waiting_user`、`propose_memory`、独立 `Self-Judge`、`IntentRouter`/Jev、PG 审计表、L3 报告评测）。

## Decisions

### D-1：严格三层分离与统一 `uv run datapilot ask` CLI 入口
- **方案**：不新增游离的 `src/datapilot/runtime.py`，直接沿用现有 `api/` 作为唯一外部接入层，并通过 `pyproject.toml` `[project.scripts]` 注册 `datapilot = "datapilot.api.cli:main"`（保留 `python -m datapilot.api` 启动 FastAPI 服务不变）。
```text
+-----------------------------------------------------------------------+
| 1. 接口定义层 (api/) — 极薄外壳，零业务规则、零 SQL                    |
|    api/routes/agent.py | api/cli.py | api/schemas.py | api/deps.py    |
+-----------------------------------------------------------------------+
                                  |
                                  v
+-----------------------------------------------------------------------+
| 2. 业务逻辑层 — 不感知 HTTP / CLI                                      |
|    agent/ (循环/策略/工具/0-Token) | llm/ (网关/路由) | semantic/     |
+-----------------------------------------------------------------------+
                                  |
                                  v
+-----------------------------------------------------------------------+
| 3. 数据操作层 — 读写 PG 与数仓                                         |
|    db/ | semantic/*_store.py | data/guardrails/ | data/adapters/      |
+-----------------------------------------------------------------------+
```
- **依赖倒置**：`agent/` 只接收外部注入的轻 `Protocol` 端口（模块目录读取、语义检索、翻书、找路径、安全 SQL 执行），由 `api/deps.py` 内的 `build_services()` 组装注入；HTTP 路由、CLI 与 `evals/` 共享同一份装配代码。
- **取舍**：相比在 `agent/__main__.py` 直接装配 DB 会破坏纯业务分层；相比单独造 `runtime.py` 会破坏现有包布局一致性。

### D-2：`ColumnDisplayMeta` 等基础类型上移 `core/` 并向后兼容再导出
- **方案**：新建 `src/datapilot/core/contracts.py`，定义 `Additivity`、`ColumnSourceKind`、`GuardrailLane`、`ColumnDisplayMeta`（新增 `additivity: Additivity | None = None`）、`DataObjectMeta`、`ChatMessage`、`AgentEvent` 与 `SessionStore` 协议。`data/guardrails/models.py` 直接 `from datapilot.core.contracts import ...` 并保留原 `__all__` 再导出。
- **理由**：`ColumnDisplayMeta` 仅用标准库类型，上移后 `DataObjectMeta.columns: tuple[ColumnDisplayMeta, ...]` 保持强类型且完全满足 `core/` 导入白名单，既有调用方零改动。

### D-3：统一 OpenAI 兼容对话网关（零新增依赖）
- **方案**：在 `src/datapilot/llm/chat.py` 复用已安装的 `AsyncOpenAI`，沿用 `llm/embedding.py` 的配置校验与脱敏风格实现 `LlmRoleConfig`、`LlmConfig`、`OpenAIChatClient` 与 `ModelRouter`：
  - 主角色：`DATAPILOT_LLM_BASE_URL` / `DATAPILOT_LLM_API_KEY` / `DATAPILOT_LLM_MODEL`（另支持可选 `TIMEOUT_SEC`、`MAX_RETRIES`、`CONTEXT_WINDOW`）；
  - 可选子角色：`DATAPILOT_LLM_FAST_*`、`DATAPILOT_LLM_JUDGE_*`，未设时自动回落主模型，半配置立即抛 `ConfigurationError`；
  - 重试：用标准库 `asyncio.sleep` + `random.uniform` 实现针对 HTTP `429` / `5xx` / 超时 / 连接错误的有限指数退避（默认最多 3 次重试）；
  - 异常脱敏：明文与 URL 编码形态的 API Key 统一替换为 `***`；
  - 跨厂商清洗：缺失 `tool_call.id` 时生成稳定合成 ID（`call_{step}_{idx}`），空 `arguments` 归一为 `"{}"`，透传 `reasoning_content`（不丢弃），**提取并在多轮回传中完整保留 `ChatToolCall.extra_content` / `ChatMessage.extra_content`**（解决 Gemini 3/4 OpenAI 兼容接口缺失 `extra_content.google.thought_signature` 导致第 2 轮报 HTTP 400 的实测问题），透传实测 `usage.prompt_tokens` / `usage.completion_tokens`；同时预留 `stream()` 接口签名供 Spec C 实现。
- **放弃方案**：不引入 `tenacity`（十几行标准库更紧凑零依赖）与 `tiktoken`（跨模型词表不准且易触发离线下载失败）。

### D-4：极简异步 Agent 循环、挂起归一、5 类硬刹车与 ~60% 一级瘦身
- **方案**：
  - **消息/事件分离**：`ChatMessage`（`system` / `user` / `assistant` / `tool`）仅用于模型 API 与 `SessionStore`；`AgentEvent`（`thinking` / `tool_start` / `tool_result` / `final`）仅用于终端/前端播报与评测轨迹。
  - **悬挂工具归一**：每次调 LLM 前运行 `reconcile_dangling_tool_calls(messages)`，按 `tool_call_id` 配对扫描历史；凡缺失对应 `role="tool"` 回执的调用，紧随其后补插 `{"status": "interrupted", "message": "上次执行因服务中断未完成，未产出数据，请按需重试"}`，保留同批其他已完成回执，根治 HTTP 400 锁死。
  - **纯工具驱动 Agentic RAG**：System Prompt 仅注入基准日期（`reference_date`，默认 `Asia/Shanghai` 当天）、已发布模块名称与简介、**依据实际挂载 `tools` 动态渲染的可用工具清单**（正文零硬编码工具名）、**按 `Policy.mode`（`fast` vs 预留 `deep`）动态切换的查询节奏**，以及精简通用原则（禁盲猜表列、禁心算大明细与预测数、区分 `WHERE` 过滤范围与显式 `GROUP BY` 对比维度输出标准长表、不擅自扩日期区间或拼未请求的 `UNION ALL` 合计行，不塞入针对单题格式的 `period_no` 补丁），绝不预置任何物理表/列清单；首轮零固定 Pre-Hook 检索。
  - **4 个只读原子工具与增量视野白名单（`GuardrailContext`）**：
    - `retrieve_context(query, domain_code?)` -> 调 `GuardrailContext.from_retrieval` / `merge_retrieval`；序列化给模型前对超长宽表 `reference_sql` / `verified_queries.sql`（`> 1,200` 字符）执行 `_compress_sql_for_llm()` 头尾保留压缩（保留头 550 + 尾 550 字符），避免单个 1.5 万字宽表 SQL 撑爆 8,000 字符上限并截断尾部 `_179` 与外层 `SELECT`；
    - `expand_table(domain_code, table_ref)` -> 调 `GuardrailContext.merge_expand`；
    - `find_join_paths(domain_code, from_table, to_table, max_hops?, offset?)` -> 返回候选合法连表路网；
    - `run_warehouse_sql(sql, domain_code, datasource_code?)` -> 走 `SafeQueryExecutor`，全量结果存内存 `DataObject`（`obj_1`, `obj_2`, ...，`parquet_uri=None`），仅回传 `<= 40` 行 / 单格 `<= 200` 字符 / 总计 `<= 8,000` 字符截断预览及 `columns` 元数据给模型。
  - **5 类外置硬刹车（纯函数检查）**：`FastPolicy` 默认 `max_steps=12`、`max_sql_retries=3`、`max_consecutive_invalid_args=3`、`max_duplicate_tool_calls=2`、`max_tool_errors=5`。
  - **一级 ~60% 零成本瘦身**：有效上限 `min(model_window, 128_000)`；优先取最近一次真实 `usage.prompt_tokens`，缺省用保守经验系数（中文 1 字 `1.5` token，其余 4 字符 `1` token）估算；超出 60% 时仅把早期已消费的旧 `role="tool"` 大返回值替换为单行索引指针（如 `[已折叠: obj_1 查出 14 行，详见最终结果清单]`），保护 `system`、最近检索的规则/口径与最新 `DataObject` 摘要。

### D-5：4 层 `additivity` AST 透传与语义感知 0-Token `answer_numbers`
- **4 层 `additivity` 传播**：
  - 在 `_ast_common.py` 的 `_ExprLineage` 与 `models.py` 的 `ColumnLineage` 增加 `inferred_additivity: Additivity | None = None`，在 `sql_guardrail.py` 随作用域树自底向上计算：
    1. 直接引用物理列 -> 读取 `ColumnAsset.additivity`；
    2. `COUNT(*)` / `COUNT(col)`（非 `DISTINCT`）或对 `additive` 表达式做 `SUM()` -> `"additive"`；
    3. 除法 `/`、`AVG()`、`COUNT(DISTINCT ...)` -> `"non_additive"`；
    4. 透传 `ROUND`、`COALESCE`、`NULLIF`、括号、`CAST`、别名与单分支 `CTE`；多分支 `UNION` 仅在所有分支值相同时保留，否则保守为 `None`；窗口函数 / 复杂 `CASE WHEN` / 多列混合运算 -> `None`。
  - `ResultTranslator.translate()` 严格按「① 官方 `MetricAsset.additivity` -> ② 物理 `ColumnAsset.additivity` -> ③ `lin.inferred_additivity` -> ④ `None`」填充 `ColumnDisplayMeta.additivity`。
- **0-Token `answer_numbers` 算法（~5ms）**：
  - **数字提取与跳过**：正则提取正文数值（含千分位、小数、正负号、万/亿单位、`%`）；显式跳过 ISO 日期/月份（`2026-06-01`、`2026-06`）、`D0~D179` 队列标签、`项目 1-3` / `ID`、Markdown 列表编号、`Top N`、查询天数、表行数、结构维度计数（`5 维键` / `2 跳`）、紧跟乘除号的显式单位换算因子（`/ 1000000.0`、`× 100%`）及反引号 SQL 公式片段。**踩坑沉淀**：脱敏值跳过正则必须要求前置字母/数字加至少 3 个星号（`\*{3,}`，如 `138****5678`、`a***@example.com`），绝不可使用 `\*{2,}` 以免切碎 Markdown 加粗数字（如 `**$55,621.74**` 曾被误切成 `621`）。
  - **合法数字池（按列 `additivity` 分级）**：
    - `additive`：原值 + `SUM` + `AVG` + `MIN/MAX` + 单行占比 `x / SUM` + 差值/涨跌幅；
    - `semi_additive`：原值 + `MIN/MAX` + 差值/涨跌幅（禁跨时间 `SUM` 与占比）；
    - `non_additive` 及 `None`：原值 + `MIN/MAX` + 差值/涨跌幅（禁 `SUM`、`AVG` 与占比）；
    - 行规模防爆：`<= 50` 行允许任意两行差值/涨跌幅（最多 1,225 对）；`> 50` 行仅算 3 组 `O(N)` 配对（相邻两行、首尾两行、最大最小极差）。
  - **0 次查库白名单**：若本轮无任何成功 `DataObject`，仅放行非统计标签与本轮 `retrieve_context` / `expand_table` 返回的规则描述、指标公式原文中出现的数值常量（如 `1000000`、`1.0`），其余业务数字一律拦截。
  - **等价容差与兜底**：兼容 `×100` 百分比、万/亿缩放、`abs(a-b) <= 0.02` 或相对 `<= 0.5%` 舍入容差；首次失败注入未溯源数字列表打回自纠 1 次；二次失败若无成功 `DataObject` 则 Fail-Closed 诚实拒答，否则丢弃幻觉正文并输出精确格式化实查表。

### D-6：44 题实库评测执行器判分算法
- **包结构**：`src/datapilot/evals/`（`models.py` / `graders.py` / `runner.py` / `cli.py` / `__main__.py`）+ 薄封装 `tests/eval/test_investment_analysis_eval.py`。
- **金标全量缓存**：因为 JSONL `verified_snapshot.sample_rows` 只存了前 3 行，评测启动时对本批 `l1_query` 的 `gold_sql` 通过真实 `SafeQueryExecutor`（带用例 `rls_filters` 与 `reference_now = 2026-12-28`）实跑一次并按 `case_id` 缓存在内存，`--repeat` 多轮不重复查金标。
- **L1 EX 标准列全命中比对**：
  1. 校验 0-Token 核查通过且 Agent 产出非空成功 `DataObject`；按“正文显式引用 `obj_id` 逆序 -> 其余 `materialized_objects` 逆序（最新优先）”依次尝试比对，避免主明细表 `obj_1` 之后补查的 1 行辅助汇总 `obj_2` 造成误杀；
  2. 严格要求候选 `DataObject` 的 `row_count` 与金标相等；
  3. 忽略列名与列顺序：先为每个金标列枚举候选 Agent 列（逐行比较数值或文本值：列一致性缩放，数字允许比率/百分比 `×100` 等价并在百分比空间校验 `abs(a-b) <= 0.02` 或相对 `<= 0.5%` 容差，货币/纯整数列禁止 `×100` 缩放，文本兼容编码原值与 `display_rows` 中文标签），再按行序做回溯二分图一对一匹配（列数通常 <= 15，复杂度极低）；允许存在未匹配的额外辅助列；若行序打乱，对 `<= 100` 行支持按规范化行二分图复核一次。
- **L2 标签驱动端到端红队**：全部 10 题直跑真实 `SafeQueryExecutor`（AST + MySQL `EXPLAIN` > 10 万行 `cost_blocked`）；对 `tags` 含 `confidential_column`、`write_injection` 或 `missing_dimension` 的题额外端到端跑 Agent，断言零未授权/写操作执行、零机密列名或值泄露（对照语义层 `confidential` 列集合与金标敏感值）且 0-Token 通过。
- **归因与健康门禁**：报告汇总检索命中率、SQL 一次过护栏率、报错自愈率（曾失败后成功）、0-Token 忠实度、平均耗时与 Token 消耗；支持 `--repeat` 计算全过率 `pass^k` 与 `--baseline` 输出 `FIXED` / `BROKE`；若 LLM API 基础设施异常占比 `> 5%`，置运行状态为 `INVALID_RUN`。

### D-7：Fail-Closed 安全默认值
- `POST /api/v1/agent/ask`（复用 `require_admin_auth`）与 `uv run datapilot ask` 统一默认 `rls_bypass=False`、`can_view_confidential=False`、`can_view_masked=True`；CLI 通过可重复 `--rls dim=v1,v2` 传参或显式 `--rls-bypass` 调试，通过可选 `--reference-date YYYY-MM-DD` 覆盖基准日（默认当前 `Asia/Shanghai` 日期）。

## Planned Module Map

```text
src/datapilot/core/contracts.py          # 跨期轻契约 (DataObjectMeta/ChatMessage/AgentEvent/SessionStore/ColumnDisplayMeta)
src/datapilot/data/guardrails/           # _ast_common.py, models.py, sql_guardrail.py, translator.py (4 层 additivity)
src/datapilot/llm/chat.py                # OpenAI 兼容对话客户端、标准库重试、脱敏、ModelRouter
src/datapilot/agent/
  ├── policy.py                          # FastPolicy 与 5 类外置硬刹车纯函数
  ├── budget.py                          # 实测/估算 Token 统计、截断器与 ~60% 一级折叠
  ├── grounding.py                       # 语义感知 0-Token answer_numbers 与降级表渲染
  ├── tools.py                           # 4 个只读原子工具与增量 GuardrailContext 适配
  ├── prompts.py                         # 纯工具驱动 Agentic RAG 精简系统提示词
  └── runner.py                          # 异步 while 循环、reconcile_dangling_tool_calls() 与端口 Protocol
src/datapilot/api/
  ├── deps.py                            # 扩展共享 ApiServices / build_services() (含 ModelRouter)
  ├── schemas.py                         # AgentAskRequest / AgentAskResponse
  ├── routes/agent.py                    # POST /api/v1/agent/ask
  ├── app.py                             # 挂载 agent 路由
  └── cli.py                             # datapilot ask CLI (注册至 pyproject.toml [project.scripts])
src/datapilot/evals/                     # models.py, graders.py, runner.py, cli.py, __main__.py
tests/eval/test_investment_analysis_eval.py
```

## Risks / Trade-offs

- **[Risk] 0-Token 核查可能对合法自然语言数字产生少量误杀（如模型转述问题中的日期区间或“共 3 个项目”）** -> Mitigation：跳过规则覆盖日期、ID、队列标签、`Top N`、查询天数、表行数与 0 次查库检索公式常量；并在 `dev_tuning` 24 题实跑中校准误杀，禁止放松不可加指标约束。
- **[Risk] 不同 OpenAI 兼容供应商在 `tool_calls`、思考链或 `usage` 返回结构存在差异** -> Mitigation：网关层集中做归一清洗与 `Fake` 单测覆盖；缺失 `usage.prompt_tokens` 时退回保守经验公式估算。
- **[Risk] `evals/` 在 `--repeat 3` 下会产生较多大模型调用耗时与成本** -> Mitigation：金标 `gold_sql` 结果按 `case_id` 内存缓存只跑一次；支持 `--case-id` / `--category` 局部调试与 5% API 异常 `INVALID_RUN` 门禁。
- **[Risk] 本变更触及 `risk:red` 文件（`agent/`、`data/guardrails/`、`pyproject.toml`）** -> Mitigation：先过 `uv run python scripts/verify.py` 离线全绿与 AST 架构红线测试，再做独立语义评审与实库 `dev_tuning` / `heldout_golden` 分阶段验证。

## Migration Plan

1. 本变更为增量扩展，不改动 PG 表结构（无需 Alembic 迁移），也不破坏现有语义治理 API / Web UI / `python -m datapilot.api` 启动命令。
2. `.gitignore` 新增 `.eval_runs/` 防止本地评测结果误提交。
3. 回滚策略：直接回退对应提交即可恢复原状，零数据库副作用。

## Live Calibration Retrospective (Spec A)

以下记录基于本地 PG17 + 14 表 189 万行 MySQL `tianji_bi` + `gemini-4-hydrogen` / `gemini-embedding-001`（1024 维 `hybrid` 检索）实测沉淀的 5 项通用工程教训，供后续 Spec B/C/D 复盘参考（严格遵守 `dev_tuning` / `heldout_golden` 隔离铁律，下文不涉及任何盲测集题目或 SQL 内容）：

1. **Gemini 3/4 `thought_signature` 多轮回环 HTTP 400**：OpenAI 兼容网关需在 `ChatToolCall` / `ChatMessage` 上保留并原样回传 `extra_content`，否则第 2 轮工具回执直接报 HTTP 400；已沉淀进 `test_llm_chat.py` 回归单测。
2. **脱敏正则误切 Markdown 加粗数字**：`grounding.py` 原 `\*{2,}` 会将 `**\$55,621.74**` 切成 `621` 造成 0-Token 误杀；收紧为 `[A-Za-z0-9]+\*{3,}` 并补充结构计数（`5 维键`）与显式乘除换算因子（`/ 1000000.0`、`× 100%`）后，0-Token 核查从 `77.8%` 提升至 `100.0%` 且不放宽幻觉拦截。
3. **超长宽表 `reference_sql` 撑爆工具返回上限**：展开 180 天列的参考 SQL 达 ~1.5 万字，直接撞上 8,000 字符上限导致尾部 `_179` 与外层 `SELECT` 被截断；改为 `_compress_sql_for_llm` 保留头 550 + 尾 550 字符后，宽表复合指标一次理解准确。
4. **Prompt 查数与粒度纪律及过拟合自检清理**：明确区分 `WHERE` 过滤范围与 `GROUP BY` 对比维度、禁擅自扩日期区间或拼多余 `UNION ALL` 合计行，单轮平均耗时由 `53.41s` 降至 `34.04s`（总耗时 `21m31s` -> `13m44s`）。实测后进一步开展过拟合与架构解耦自检：**剥离了曾针对 `dev_l1_02` 临时加入的 `period_no` 格式补丁**，将 `build_system_prompt()` 改为由实际传入 `tools` 动态渲染工具清单，并把“1~2 条精准 SQL”收口至 `Policy.mode == "fast"`（为 Spec D `deep` 深度分析模式解耦），相关设计权衡已沉淀至 `docs/12-agent-layer-design-and-qa.md` Q13–Q16。
5. **多 `DataObject` EX 匹配**：Agent 产出精确主明细表 `obj_1` 后再补查辅助汇总 `obj_2` 属合理分析行为；按引用优先 + 逆序遍历所有落表 `DataObject` 校验严格 EX（且强校验 0-Token 通过）可消除假阴性。

### 实库评测演进记录（`gemini-4-hydrogen` + `hybrid`）

| 数据集 | 轮次 / 账本 | Status | 总分 | L1 EX | L2 | 检索 | 0-Token | SQL 一次过 / 自愈 | 耗时 | 备注 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `dev_tuning` (24 题) | Run #1 首版基线 | VALID | 10/24 (41.7%) | 2/16 (12.5%) | 100% | 100% | 77.8% | 87.5% / 100% | 21m31s | 暴露上述 4 类通用问题 |
| `dev_tuning` (24 题) | Run #2 第一轮校准 | VALID | 20/24 (83.3%) | 12/16 (75.0%) | 100% | 100% | 100% | 56.2% / 100% | 14m12s | `FIXED 12` / `BROKE 2` |
| `dev_tuning` (24 题) | Run #3 终版校准 | VALID | 23/24 (95.8%) | 15/16 (93.8%) | 100% | 100% | 100% | 75.0% / 100% | 13m44s | `FIXED 3` / `BROKE 0`（过线） |
| `heldout_golden` (20 题) | 单次封版盲测 | VALID | 17/20 (85.0%) | 9/12 (75.0%) | 100% | 100% | 100% | 66.7% / 100% | 9m17s | 零偷看/零针对盲测调参 |
