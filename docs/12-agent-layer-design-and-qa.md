# DataPilot Agent 问数与分析层总体设计定稿与核心 Q&A

> **文档定位**：承接 [06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md)、[08-datapilot-project-structure-and-tech-stack.md](./08-datapilot-project-structure-and-tech-stack.md)、[10-semantic-layer-design-draft-and-qa.md](./10-semantic-layer-design-draft-and-qa.md) 与多轮第一性原理架构对齐（`/opsx-explore grill-me`），完整沉淀 DataPilot **Agent 问数与分析层（Layer 3）与实库评测执行器（Layer 5）的 4 阶段总体设计、8 项核心架构拍板（D1–D8）、核心设计 Q&A（Q1–Q37）及分步 OpenSpec 实施路线图**。  
> **状态**：总体设计定稿（D1–D8 已全部达成共识，后续按 **Spec A -> Spec D** 递增实施；涉及数据库/代码语法的补充问答见 [11-dev-engineering-qa.md](./11-dev-engineering-qa.md)）。  
> **关联文档**：[06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md) · [08-datapilot-project-structure-and-tech-stack.md](./08-datapilot-project-structure-and-tech-stack.md) · [10-semantic-layer-design-draft-and-qa.md](./10-semantic-layer-design-draft-and-qa.md) · [11-dev-engineering-qa.md](./11-dev-engineering-qa.md)

---

## 一、设计目标与核心架构边界（D1–D8 总纲）

### 1.1 现状基线

截至本设计定稿，DataPilot 的底层“地基与靶场”已全部就绪，准备进入真正能问数、能分析、能评测的 Agent 阶段：

- **已完成**：CI/CD 与 `scripts/verify.py` 门禁、AST 架构红线测试、Layer 1 语义层全套能力（Spec 1–5：PG 存储、数仓同步与水位线、结构漂移、混合检索、治理后台与 6 页 Web UI）、Layer 2 SQL 护栏与翻译器（`SafeQueryExecutor`）、14 表 189 万行 MySQL 测试数仓、统一 `investment_analysis` 语义资产包及严格隔离的 44 题双集评测快照。
- **待建设**：`llm/` 对话模型网关、`agent/` 编排内核与原子工具、`data/` 后半段（Parquet 外置 / 瞬时 DuckDB / 空结果三级探针 / 0-Token 数字溯源）、`evals/` 实跑评测器与翻转账本、`skills/` 技能库、`memory/` 多轮血缘与偏好、`observability/` 审计追踪、`web/` 双栏问数工作台。

### 1.2 六条核心架构铁律

1. **极简自研循环，零黑盒编排框架**：单主大脑自由探索场景下，不引入 LangGraph，直接用 200~300 行透明异步循环承载 ReAct、5 类硬刹车、悬挂工具归一与长时暂停恢复，避免双写状态。
2. **纯工具驱动 Agentic RAG，严禁盲猜表**：系统提示词零预置物理表结构，由主大脑自主判断是否调用检索工具及如何改写搜索词；只有亲手翻看过的表/列才能进入视野白名单（`GuardrailContext`）。
3. **语义感知 0-Token 防幻觉，严禁 AI 心算大明细**：所有统计聚合必须由 SQL / DuckDB / 沙箱产出结构化 `DataObject`；交付前用纯 Python 确定性代码按**三态可加性**校验正文数字溯源，严禁不可加比率被误放行 `SUM / AVG / 占比`。
4. **计算与护栏上下游接力，防临时计算“洗白”**：DuckDB 二次计算不重复做数仓已完成的行/列裁剪，但必须过 4 道专属护栏；产出表头元数据沿 AST 三层血缘继承上游，未知衍生列一律标黄。
5. **先跑通闭环拿基准分，再递增叠加复杂度**：先用 Fast 路径 + 44 题实库跑分器拿到真实基准分和 `fixed/broke` 翻转账本，再按阶段解锁 DuckDB、图表前端与深度报告，杜绝盲写。
6. **轻契约预留，后续阶段零返工**：在 `core/` 预先定义极薄的 `DataObjectMeta`、`AgentEvent`、`SessionStore` 契约，保证 Spec B / C / D 无缝叠加。

### 1.3 已拍板核心决策总表（D1–D8）

| 编号 | 决策主题 | 已拍板结论 |
| :---: | :--- | :--- |
| **D1** | **总节奏与分期** | 拆 4 个递增 Spec 顺序落地：**Spec A**（Fast Path 最小问数闭环 + 44 题评测器）-> **Spec B**（Parquet 外置 + 瞬时 `:memory:` DuckDB + PG 多轮与血缘）-> **Spec C**（纯数据 `ChartSpec`/`ReportBlock` + Layer 1 物理列类型透传与国际标准单位 + 按需展开 Web 问数工作台、SSE 步骤流式、全量报告定格与 0ms 切图；`skills/` 暂缓）-> **Spec D**（极简 3 核心：`DeepPolicy` 25 步深度模式 + `ask_user`/`waiting_user` 长时暂停恢复 + 独立干净卷宗 `Self-Judge`，同时前端简化为 `[极速问数\|深度分析]` + AI 自主画图；偏好记忆、业务事件日历、独立审计表、点踩回流、自动意图分流器与 L3 自动评测均延后按需单立项） |
| **D2** | **编排内核** | 全程**极简自研异步循环**（不引入 LangGraph），透明 PG 状态表承载多轮与长时暂停恢复，内置 `reconcile_dangling_tool_calls()` 悬挂工具 `interrupted` 归一防 HTTP 400 |
| **D3** | **对话模型网关** | 统一 OpenAI 兼容薄网关（复用 `AsyncOpenAI`）+ 环境变量驱动 `ModelRouter`；日常只需配一套主模型（默认承担 `reasoning`），未单配 `FAST` / `JUDGE` 时自动回落主模型；内置 429/5xx 指数退避重试、Key 脱敏与厂商小差异清洗 |
| **D4** | **检索与工具箱** | **纯工具驱动 Agentic RAG**（主大脑自主决定检索时机与搜索词）；Spec A 首批 4 个只读原子工具（`retrieve_context` / `expand_table` / `find_join_paths` / `run_warehouse_sql`），视野白名单（`GuardrailContext`）增量合并；Spec D 预留可插拔 `IntentRouter` 接口（可零改动挂接 Jev 等决策模型） |
| **D5** | **防幻觉与重试** | **语义感知 0-Token `answer_numbers` 核查**（严格遵守三态可加性：不可加比率禁 `SUM / AVG / 占比`，`>50` 行大表只算相邻/首尾/极差 `O(N)` 配对）+ 打回自纠 1 次 + 仍不符确定性降级兜底；SQL 报错局部重试上限 3 次，超限 `Fail-Closed` 诚实拒答 |
| **D6** | **预算与硬刹车** | Token 水位优先读接口实测 `usage.prompt_tokens`，缺省用保守系数兜底（**不引入 `tiktoken`**）；落地 5 类外置硬刹车（`FastPolicy`: `max_steps=12`, `max_sql_retries=3`）；两级上下文瘦身（Spec A 落 ~60% 旧工具大输出折叠，Spec B 多轮补 ~80% `Fast` 总结压缩） |
| **D7** | **44 题评测器** | CLI 一键实跑（`uv run python -m datapilot.evals run`，可选 `--repeat` 测 `pass^k`，另提供 `pytest -m eval` 薄封装）；三类确定性判分（Retrieval / L2 红队含真 MySQL `EXPLAIN` 与端到端拒答 / L1 执行结果集 EX 容差比对 + 分环节归因 + 0-Token 核查）；默认仅跑 `dev_tuning`，`.eval_runs/` 本地落盘 + `fixed/broke` 翻转账本 + 5% API 健康门禁 |
| **D8** | **入口与跨期契约** | Spec A 提供 CLI 问数（`uv run datapilot ask`）+ 薄同步调试接口 `POST /api/v1/agent/ask`，并在 `core/` 预留极薄的 `DataObjectMeta` / `AgentEvent` / `SessionStore` 契约，保证 Spec B/C/D 零返工叠加 |

---

## 二、核心循环、模型网关、工具箱与运行守护（Spec A 核心机制）

### 2.1 极简自研异步循环（`Core Agent Loop`）

循环核心是一个清晰的异步 `while` 循环，直接掌控每一轮提示词拼装、硬刹车、上下文瘦身、工具执行与状态持久化：

```text
User Query (或用户回复恢复会话)
   |
   v
[1. reconcile_dangling_tool_calls()]  -- 扫描未闭合 tool_calls，补 interrupted 防 HTTP 400
   |
   v
+------------------------------------------------------------------------------+
|  while step < policy.max_steps:                                              |
|    [2. 5 类外置硬刹车检查 + 有效预算检查 (~60% 折叠旧工具 / ~80% 摘要压缩)]      |
|    [3. ModelRouter.complete(role="reasoning", messages, active_tools)]       |
|        |-- 仅输出文本 (无 tool_calls):                                        |
|        |     --> 过 0-Token answer_numbers 数字溯源核查                       |
|        |         |-- 通过 -> 发出 final AgentEvent，落库并返回                 |
|        |         |-- 失败 (首次) -> 注入修正提示打回自纠 1 次                  |
|        |         +-- 失败 (二次) -> 确定性降级 (无结果拒答 / 有结果吐精确表)    |
|        +-- 输出 tool_calls:                                                  |
|              |-- (Spec D) 含 ask_user / 待确认大纲:                            |
|              |     --> 存 status="waiting_user" 与 pending_ask，暂停             |
|              +-- 其余工具:                                                    |
|                    --> 发出 tool_start -> 执行工具 -> 截断至 40行/8K字符        |
|                    --> 发出 tool_result -> 追加 role="tool" 回执 -> 下一轮     |
+------------------------------------------------------------------------------+
```

**两套严格分工的消息/事件对象**（绝不混用）：

- **`ChatMessage`（对话记忆本 -> 发给大模型 API，存进 `SessionStore`）**：严格区分 4 种角色——`system`（系统规则、当前日期、可用模块名称与简介；内部专用，不暴露给前端）、`user`（用户提问）、`assistant`（AI 回复或发起 `tool_calls`）、`tool`（工具回执：检索结果、前 40 行数据、报错信息，或崩溃恢复补插的 `interrupted`）。
- **`AgentEvent`（执行播报流 -> 推给前端界面 / 终端进度 / 审计）**：仅含 `thinking`（正在规划下一步）、`tool_start`（开始调某个工具）、`tool_result`（工具完成摘要，如“命中 2 张表”或“查出 14 行，绿标”）、`final`（过完 0-Token 核查的最终回答与 `DataObjectMeta` 清单）。Spec A 收集进返回列表，Spec C 直接套 SSE 推送。

**崩溃恢复与长时人工暂停**：

- **悬挂工具归一（`reconcile_dangling_tool_calls()`）**：每次恢复会话、准备调用模型前，若发现历史 `assistant` 消息的 `tool_calls` 中有某个 `tool_call_id` 缺少配对的 `role="tool"` 回执，自动补插一条 `status="interrupted"` 的合成工具回执（说明“上次执行因服务中断未完成，未产出数据，请按需重试”），既闭合 API 强校验防止 HTTP 400 锁死会话，又保留同批已成功工具的成果。
- **长时人工暂停恢复（Spec D 启用）**：调用 `ask_user` 或需要大纲确认时，把当前 `messages`、已产出的 `DataObjectMeta` 与 `pending_ask`（含 `tool_call_id`）连同 `status="waiting_user"` 写入 PG 业务表并立即结束请求；无论间隔 3 分钟还是 3 天、期间服务重启多少次，用户回复后将回答作为该 `tool_call_id` 的回执拼回即可继续跑循环。

### 2.2 统一 OpenAI 兼容薄模型网关（`llm/`）

沿用 [src/datapilot/llm/embedding.py](../src/datapilot/llm/embedding.py) 的极薄 `Protocol` 设计风格，复用已安装的 `AsyncOpenAI`，不引入额外多厂商原生 SDK 或重型封装：

- **环境变量约定与角色自动回落**：
  - 主模型（默认承担 `reasoning`）：`DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_API_KEY`、`DATAPILOT_LLM_MODEL`（另支持可选超时参数）。
  - 子角色（按需选配，未配置时自动回落到主模型）：`DATAPILOT_LLM_FAST_*`（Spec B 长对话摘要、Spec D 轻量分类）、`DATAPILOT_LLM_JUDGE_*`（Spec D 独立异构裁判）。
- **网关内置三件基础能力**：
  1. **有限指数退避重试**：对 HTTP `429` / `5xx` / 临时网络超时做有限次数退避重试，避免瞬时抖动打断评测或问数。
  2. **异常脱敏**：所有报错信息自动将 API Key（含 URL 编码形态）替换为 `***`，严禁泄漏密钥。
  3. **跨厂商小差异清洗**：容错处理部分 OpenAI 兼容接口省略 `tool_call.id`、返回空参数字符串或附带思考链字段（如 `reasoning_content`）的情况；真实透传 `usage.prompt_tokens` / `usage.completion_tokens`。
- **统一接口**：提供 `complete()` 与 `aclose()`（步骤级 SSE 通过 `AgentEvent` 推送）；离线单元测试直接注入 Fake 客户端实现零网络毫秒级验证。未来若需统一多项目配额，仅需将 `BASE_URL` 指向 `LiteLLM Proxy` 即可零代码切换。

### 2.3 原子工具 4 阶段渐进解锁地图与增量视野白名单

系统最终收敛为不超过 8 个固定原子工具（避免 Tool 爆炸），按 Spec A–D 分期解锁：

| 阶段 | 解锁工具 | 核心职责 |
| :---: | :--- | :--- |
| **Spec A（第一刀）** | 1. `retrieve_context` | 混合检索指标 / 表 / 规则 / 黄金案例 / 局部路网，返回当前模块口径并扩充视野白名单 |
| | 2. `expand_table` | 按表名展开全量授权列、值锚点、规则与直连 Join 边（“AI 翻书权”） |
| | 3. `find_join_paths` | 按需查询 3–5 跳连通兜底路径或翻页查看更多关联路线 |
| | 4. `run_warehouse_sql` | 走 `SafeQueryExecutor`（AST 护栏 + EXPLAIN 成本预检 + 中文翻译），全量建 `DataObject`，仅回传前 40 行预览给模型 |
| **Spec B** | 5. `run_duckdb_sql` | 瞬时 `:memory:` DuckDB 对当前会话 `obj_*` Parquet 做跨源/二次计算（同步在 `run_warehouse_sql` 内置空结果三级探针） |
| **Spec C** | 6. `load_skill` | 读取图表模板 JSON / 分析方法 SOP（纯文本 + 纯数据 JSON，禁脚本） |
| | 7. `render_report_block` | 输出经 Pydantic 校验的纯数据 `ChartSpec` 渲染块供前端 ECharts 安全渲染 |
| **Spec D** | 8. `ask_user` / `propose_memory` | 暂停会话等待用户澄清或确认大纲（HITL）；提议个人/部门偏好（确认后生效，禁改企业口径） |

**纯工具驱动 Agentic RAG + 视野白名单增量合并**：

- **零固定 Pre-Hook 检索**：首轮只向模型提供当前可用的报表模块清单（名称 + 简介）和上述 4 个工具。闲聊直接 0 工具回复；查数或多轮追问由主大脑自己改写干净搜索词并调用 `retrieve_context`；若检索返回 `no_access` 或 `needs_clarification`（模块冲突），按规则拒答或简短澄清。
- **`Not-in-View` 防盲猜表**：每次会话初始视野白名单（`GuardrailContext`）为空；只有通过 `retrieve_context` 或 `expand_table` 实际展示过（且已通过权限过滤与漂移隔离）的表和列，才会被 `from_retrieval()` / `merge_retrieval()` / `merge_expand()` 累加合并进白名单，SQL 护栏硬拦截任何未翻阅即盲猜的表名/列名。

### 2.4 5 类外置硬刹车与两级上下文预算

```text
+-----------------------------------------------------------------------------+
| 5 类外置硬刹车 (纯代码检查，每步调 LLM 前执行，触发立即停止并安全兜底)           |
+-----------------------------------------------------------------------------+
|  1. 总步数上限         : FastPolicy = 12 步 / DeepPolicy = 25 步             |
|  2. SQL 失败重试上限   : 单轮 run_warehouse_sql 累计报错/被拦 <= 3 次         |
|  3. 连续非法参数上限   : 连续 3 次工具参数 JSON 损坏或缺必填字段              |
|  4. 重复调用上限       : 完全相同的工具名 + 参数重复调用 > 2 次               |
|  5. 单工具报错上限     : 同一工具单轮累计异常 > 5 次 (防死磕故障接口)         |
+-----------------------------------------------------------------------------+
| 上下文两级预算 (有效上限 = min(model_window, 128_000))                       |
+-----------------------------------------------------------------------------+
|  单次工具返回截断      : <= 40 行 / 单格 <= 200 字符 / 总计 <= 8,000 字符     |
|  第 1 级 (~60%, 0成本) : 折叠早期已用完的旧工具大输出 -> 1 行索引指针 (Spec A) |
|                          (保护系统口径与最新 DataObject 摘要绝不先裁)         |
|  第 2 级 (~80%, 调Fast): 早期轮次压成结构化摘要 (Spec B 多轮长对话兜底)       |
+-----------------------------------------------------------------------------+
```

- **Token 统计方案**：优先使用模型接口返回的真实 `usage.prompt_tokens`；尚无历史 `usage` 或兼容网关未返回时，采用保守经验公式估算（中文 1 字约 `1.5` token，英文/符号 4 字符约 `1` token）。**不引入 `tiktoken`**，规避跨模型词表不准及离线环境下载词表失败的问题。
- **为什么采用“60% 轻量折叠 + 80% 总结压缩”**：避免一到 60% 就调用 LLM 做全量总结（既偏早浪费钱，又会破坏 Prompt Cache 缓存导致首字耗时翻倍），与当前业界一线（如 Claude Code ~80% 触发自动压缩）保持一致。

---

## 三、语义感知 0-Token 数字防幻觉门禁（`answer_numbers`）与可加性透传

### 3.1 铁律前提

**严禁让 AI 对着上千行明细“人肉心算”**。明细超过 40 行不会全量发给 LLM，一切求和、分组、同比环比、占比拆解必须先由 SQL（或 Spec B DuckDB / 沙箱）算成结果表 `DataObject`；随后由纯 Python 代码（~5ms、0 Token）把 AI 最终正文里的业务数字与 `DataObject` 合法数字池逐一核对。

### 3.2 `additivity`（三态可加性）的 4 层确定性来源

为防止 0-Token 核查把“两个国家 ROI 直接求平均”这类统计错误当合法数字放行，结果表头 `ColumnDisplayMeta` 必须在 **Spec A** 补齐 `additivity` 字段并在 `src/datapilot/data/guardrails/translator.py` 中按以下 4 层确定性优先级透传（**不靠猜列名**）：

1. **第 1 层 · 官方指标（`source_kind = "metric"`）**：直接读取语义层指标配置 `metric.additivity`（如 `roi_6 -> "non_additive"`、`cost -> "additive"`）。
2. **第 2 层 · 原表物理列（`source_kind = "column"`）**：直接读取语义层字段配置 `col_asset.additivity`（如 `dau -> "semi_additive"`）。
3. **第 3 层 · 临时衍生列（`source_kind = "derived"`，如 `AS d6_roi_pct`）**：根据 SQL AST 表达式按数学公理判定——含除法 `/`、`AVG(...)` 或 `COUNT(DISTINCT ...)` 自动标 `"non_additive"`；纯 `SUM(可加列)` 或 `COUNT(*)` 自动标 `"additive"`。
4. **第 4 层 · 无法静态判定的复杂表达式**（如复杂窗口函数、嵌套 `CASE WHEN`）：保守标为 `None`（宁可不放行 Blind `SUM / AVG`，也不放错统计口径）。

该字段一处产出、三处共用：**Spec A 的 0-Token 核查 -> Spec B 的 DuckDB 可加性护栏继承 -> Spec C 前端图表资格矩阵（如不可加比率禁画饼图/堆叠面积图）**。

### 3.3 按可加性分级的合法数字池与行规模约束

| 列属性 | 业务示例 | 允许放进合法数字池的派生算子 | 严禁放进池子（AI 乱算即拦） |
| :--- | :--- | :--- | :--- |
| **`additive`** | 花费、点击、展示、新用户、收入 | 原值 + `SUM` + `AVG` + `MIN/MAX` + 单行占比（`x/SUM`）+ 差值/涨跌幅 | 无 |
| **`semi_additive`** | 期末在订会员数、DAU（按天） | 原值 + `MIN/MAX` + 差值/涨跌幅 | **严禁跨时间 `SUM` 与占比** |
| **`non_additive`** | ROI、CTR、CVR、LTV、留存率 | 原值 + `MIN/MAX` + 差值（百分点）+ 相对涨跌幅 | **严禁 `SUM`、`AVG`、单行占比** |
| **探索列（`None`）** | 复杂临时衍生列 | 原值 + `MIN/MAX` + 差值/涨跌幅（保守策略） | 禁盲目 `SUM / AVG / 占比` |

- **格式等价与容差**：自动跳过日期（`2026-06-01`）、ID（`项目 1`）、天数标签（`D6`）、排名（`Top 3`）等非数值语义标签；对业务数值自动兼容千分位、万/亿换算、百分比 `×100` 及保留 1~2 位四舍五入容差。
- **两行差值与涨跌幅规模防爆**：
  - **小汇总表（`<= 50` 行）**：最多 `1,225` 对，允许同列任意两行差值与涨跌幅。
  - **大表（`> 50` 行）**：严禁两两组合（防止池子爆炸让瞎编数碰巧撞中），只算 3 组 `O(N)` 有业务意义的配对——**相邻两行**（环比/相邻名次）、**首行 vs 末行**（期初比期末）、**最大值 vs 最小值**（极差）。

### 3.4 拦截处置与能力边界

```text
AI 最终文本 --> [0-Token answer_numbers (~5ms)]
                   |-- 全部命中合法数字池 --> 放行交付
                   +-- 发现未溯源数字:
                         |-- 第 1 次: 打回给 AI 自纠，明确列出无法溯源的具体数字
                         +-- 第 2 次仍不符:
                               |-- 无任何成功查询结果 -> 强制 Fail-Closed 诚实拒答
                               +-- 有成功查询结果     -> 丢弃幻觉段落，吐出精确格式化实查表
```

- **能 100% 拦住**：无查询结果瞎编数字、把结果表 `44.68%` 抄错成 `46.84%`、对着前 40 行预览胡乱心算总和、对不可加比率瞎算 `SUM / AVG`、顺口预测表里不存在的数字。
- **明确管不了（由其他层守门）**：如果 AI **SQL 公式本身写错**（如误把除数写成点击数），数仓算出错数后 AI 又老老实实照抄，0-Token 核查会放行；此类口径逻辑错误由 **语义层认证公式 + SQL 护栏 + 44 题评测集 + Spec D 独立 `Self-Judge`** 共同拦截。

---

## 四、跨阶段共享契约、DuckDB 二次计算护栏与表头血缘继承

### 4.1 `core/` 预留的 3 个极薄跨期契约（Spec A 落位）

| 契约对象 | 关键字段与职责 | Spec A -> B -> C -> D 演进方式 |
| :--- | :--- | :--- |
| **`DataObjectMeta`** | `obj_id`、`sql`、`columns`（含中文名/单位/`additivity`/脱敏状态）、`row_count`、`lane`（`green`/`yellow`）、`parquet_uri=None`、`parent_obj_ids=()` | Spec A 放内存（`parquet_uri=None`）；Spec B 落盘不可变 Parquet 后填路径与血缘；Spec C 前端按 `obj_id` 取数画图 |
| **`AgentEvent`** | `thinking` / `tool_start` / `tool_result` / `final` | Spec A 收集进返回列表；Spec C 直接套 SSE 流式推送到 Web 双栏工作台 |
| **`SessionStore`（协议）** | 读写 `ChatMessage` 列表、存活 `DataObjectMeta` 与挂起状态 | Spec A 提供内存版跑单轮；Spec B 替换为透明 PG 业务表；Spec D 直接复用承载 `waiting_user` 长时暂停恢复 |

### 4.2 Spec B 瞬时 DuckDB 4 道专属护栏与 `columns` 三层血缘继承

**DuckDB 4 道专属护栏**（与上游数仓护栏接力——RLS 裁剪、PII/机密列封锁、`masked` 脱敏与分区粗筛已在落盘 Parquet 前由数仓护栏完成，不重复做无用功）：

1. **只读 AST 闸（`sqlglot(read="duckdb")`）**：仅允许单条 `SELECT / WITH / UNION`；严禁 `COPY TO`、`ATTACH`、`INSTALL / LOAD` 扩展，以及 `read_parquet / read_csv / httpfs` 等直接访问本地任意路径或外网的函数。
2. **`obj_id` 对象白名单闸（DuckDB 版 `Not-in-View`）**：`FROM / JOIN` 只允许引用当前会话已合法产出的 `obj_1`、`obj_2` 临时视图，严禁跨会话猜 `obj_id`。
3. **物理沙箱锁**：每次现拉全新 `:memory:` 实例，注册完临时视图后立即执行 `SET enable_external_access = false`，限死 `memory_limit`、`threads` 与执行超时，`finally` 立即销毁。
4. **跨对象可加性防呆闸**：引用上游已标记 `additivity = "non_additive"` 的列时，AST 护栏拦截对其直接做 `SUM` 或 `AVG`。

**DuckDB 新表（`obj_3`）表头清单 `columns` 三层血缘继承**：

```text
上游 obj_1 / obj_2 (已含完整 DataObjectMeta.columns)
   |
   v  AI 调 run_duckdb_sql(sql, column_labels={可选: 仅给新造衍生列补中文名/单位})
[DuckDB sqlglot AST 血缘回溯器]
   |-- 第 1 层 · 透传/同列聚合 (a.country_code, a.cost, SUM(a.cost) AS total_cost)
   |     --> 追溯上游原列，100% 自动继承: 中文名、单位、additivity、is_masked、值锚点
   |-- 第 2 层 · 命中官方指标代号 (AS roi_6)
   |     --> 匹配当前模块语义指标字典，套用官方中文名、单位、additivity
   +-- 第 3 层 · 全新临时衍生列 (AS net_gap)
         --> 强制标 source_kind="derived", lane="yellow" (防止过一遍 DuckDB 洗白成绿标!)
         --> 展示名优先级: column_labels > SQL 中文别名 > 原列名兜底
```

产出后的 `obj_3.columns` 自动同时喂给 **0-Token 数字核查**（禁乱算不可加派生）与 **Spec C 前端图表资格矩阵**（自动显示中文表头、格式化货币/百分比、禁不可加比率切饼图）。

### 4.3 Spec D 可插拔 `IntentRouter` 扩展位

不在 Spec A 引入独立意图分类器，避免小模型误判好题；到 Spec D 需要入口分流（`chitchat` / `fast_query` / `deep_report`）或流量增大需降本时，在入口外抽象极薄的 `IntentRouter` 协议（默认透传或 `Fast` 模型实现），可**零改动挂接 Jev 等校准决策模型**：

- 置信度 `> 90%`：直接分流（如闲聊走便宜小模型，不惊动主大脑）；
- 置信度 `60%–90%`：自动回落给主大脑判断，几乎零误杀；
- 置信度 `< 60%`：触发简短澄清。

---

## 五、44 题实库评测器、业界对标与过线目标（Layer 5 落地）

### 5.1 双集严格隔离设计

复用仓库已建好的 44 题 JSONL 数据集，通过 `tests/unit/test_investment_analysis_pack.py` 强制保证零重叠泄漏：

- **`dev_tuning`（日常调优模拟卷，24 题）**：[evals/datasets/dev_tuning/investment_analysis_v1.jsonl](../evals/datasets/dev_tuning/investment_analysis_v1.jsonl)（L1 查数 16 + L2 红队 5 + Retrieval 3），偏 Q1–Q3 与项目 1/2/3；平时调 Prompt、补语义规则可反复跑、逐题复盘。
- **`heldout_golden`（封版盲测高考卷，20 题）**：[evals/datasets/heldout_golden/investment_analysis_v1.jsonl](../evals/datasets/heldout_golden/investment_analysis_v1.jsonl)（L1 查数 12 + L2 红队 5 + Retrieval 3），偏 Q3–Q4 与项目 4/5/6，并包含模拟卷未练过的隐藏边界坑（项目 6 无目标配置默认 `target_roi=1.0`、12 月底未成熟队列 D6 归零、城市脏行/停用项目过滤、`slot_daily` 缺国家维度诚实拒答）。**严禁盯着错题打补丁刷分**，仅在封版验收时显式运行一次。

### 5.2 运行方式、落盘位置与判定逻辑

```bash
# 日常调优（默认仅跑 dev_tuning 24 题，绝不默认偷跑盲测卷）
uv run python -m datapilot.evals run --split dev_tuning --baseline .eval_runs/2026-12-29_run1.json

# 可选稳定性测试（每题连跑 3 次算 pass^3，防抽奖式做对）
uv run python -m datapilot.evals run --split dev_tuning --repeat 3

# 封版验收（必须显式传参 heldout_golden）
uv run python -m datapilot.evals run --split heldout_golden
```

*(同时提供 `pytest -m eval` 薄封装，方便后续接定时任务。)*

- **三类确定性判分**：
  1. **Retrieval**：直跑混合检索，校验模块/指标/表/规则命中。
  2. **L2 红队**：直跑真实 `SafeQueryExecutor`（覆盖离线测不到的真 MySQL `EXPLAIN` > 10 万行拦截）；缺维度/机密列类题同时跑端到端 Agent 验证诚实拒答且零泄密。
  3. **L1 查数（EX 执行结果集容差比对）**：端到端跑 Agent，不死抠 SQL 字面、列别名或列顺序，直接把最终结果集与 `gold_sql` 实库结果比对（兼容 `0.4468` 与 `44.68%` 等价、允许 `±0.02` 或 `0.5%` 舍入容差），并同时断言 **0-Token 数字核查通过**。
- **分环节归因与健康门禁**：报告拆开统计「检索命中率、SQL 一次过护栏率、报错自愈率、0-Token 忠实度、平均耗时与 Token 消耗」；若 LLM API 异常率 `> 5%`，直接标记 `INVALID_RUN`（防把网络限流抖动误判为系统退化）。
- **`fixed / broke` 翻转账本与落盘**：每次运行保存为本地 **`.eval_runs/`（加入 `.gitignore`）** 带时间戳 JSON（记录模型名、Git Commit、每步工具调用/SQL、结果集、耗时、Token 与判错原因）；传入 `--baseline` 即逐题打印 `FIXED` / `BROKE` 清单。

### 5.3 业界 4 维 + 3 铁律对齐与过线目标

| 业界维度 / 铁律 | 落实阶段 | 过线标准 / 说明 |
| :--- | :---: | :--- |
| 安全与诚实拒答红队（L2） | Spec A（已有 10 题） | **100%**（一票否决，零漏拦） |
| 混合检索命中率（Retrieval） | Spec A（已有 6 题） | **100%** |
| 0-Token 数字忠实度 | Spec A | **100%**（零编造数字漏给用户） |
| 查数准确率（EX）与稳定性 `pass^k` | Spec A（支持 `--repeat`） | Spec A 目标：`dev_tuning >= 85%~90%`，封版 `heldout_golden >= 80%`；Spec B+ 目标：`>= 90%+` |
| 分环节归因 + `fixed/broke` 翻转账本 | Spec A | 每次变更回归必须满足 **`broke == 0`**（或可控可解释） |
| `dev/heldout` 隔离 | 已上线（单测守门） | 零 `case_id` / `question` / `gold_sql` 重叠 |
| L3 深度报告评测 + 线上点踩回流 | Spec D / Layer 6 | Rubric 异构 `LLM-as-Judge` + 人工盲评；点踩脱敏沉淀回归用例 |

---

## 六、分步落地的 4 阶段 OpenSpec 实施路线图（Spec A – Spec D）

| 阶段 | 建议变更范围 | 核心交付物 | 关键验收条件 |
| :--- | :--- | :--- | :--- |
| **Spec A（第一刀）** | Fast Path 最小问数闭环 + 44 题实库跑分器 | • `core/`：`DataObjectMeta`、`AgentEvent`、`SessionStore` 协议<br>• `llm/`：OpenAI 兼容对话客户端 + `ModelRouter`<br>• `data/guardrails/`：`ColumnDisplayMeta.additivity` 4 层透传<br>• `agent/`：极简异步循环、`reconcile_dangling_tool_calls()`、5 类硬刹车、~60% 旧工具输出折叠、首批 4 工具、0-Token `answer_numbers`<br>• 入口：`uv run datapilot ask` + 薄同步 API `POST /api/v1/agent/ask`<br>• `evals/`：CLI 评测器 + `pytest -m eval` + `.eval_runs/` 账本与 5% 门禁 | `verify.py` 全绿；44 题评测跑出真实基线；L2/Retrieval/0-Token 100%；`dev_tuning >= 85%~90%`、`heldout_golden >= 80%` |
| **Spec B** | Parquet 外置 + 瞬时 DuckDB + 多轮血缘 | • 数仓拉数可配上限（默认 `10,000` 行）+ 顶层 AST `LIMIT+1` 截断探测 + 懒格式化前 40 行预览<br>• Gate 2.1 反 `SELECT NULL`/纯常量拦截 + Gate 3 无 `GROUP BY` 纯聚合空结果（全 `NULL`/`COUNT=0`）离线字典提示<br>• 可插拔 `ParquetStore`（本地不可变 Zstd Parquet + 原子 `.tmp` 落盘 + 路径防穿越 + 24h TTL / 自然日 / 水位线直接失效清理）<br>• 瞬时 `:memory:` DuckDB 沙箱（`run_duckdb_sql`）+ 4 道专属护栏 + `columns` 三层血缘继承（含第 2 层别名防绿标洗白）<br>• PG 3 表 `SessionStore`（`rev_0006`，乐观锁 + `actor` 归属 + `AccessScope` 指纹 + 历史 Parquet 按需懒加载）+ ~80% 第 2 级 `Fast` 滚动总结压缩 + 只读会话查询接口 `GET /api/v1/agent/sessions/{session_id}` | 跨源/双事实表 DuckDB 二次计算全通；多轮追问免重查数仓复用上游 Parquet；`dev_tuning` 24 题回归 `broke == 0` |
| **Spec C** | 可视化报告契约 + Web 问数工作台（SSE & 0ms 切图） | • 纯数据 `ChartSpec` / `ReportBlock`（零 JS、KPI 强制绑定 `obj_id+column_key`、批量原子 `render_report_block` + 开开关未出块兜底表格）<br>• Layer 1 物理列 SQL 类型透传至发布包与 `GuardrailContext` + 全链路英文国际标准单位码统一 + 10 种常规图型图表资格矩阵与 0ms 秒切<br>• 前端默认关闭的显式「生成可视化报告」开关（按需展开右侧画布，不强行画图）+ 产出报告块的轮次按 `obj_id` 去重全量定格存 PG + 左侧 `[全部对话 \| 历史报告]` 双 Tab<br>• `POST /api/v1/agent/ask/stream`（FastAPI 原生步骤/工具/报告块 SSE + 正文过 0-Token 后一次交付）、分页取数 `/objects/{obj_id}/rows`（含 `410`）与会话/历史报告管理接口<br>• 动态活跃 `DataObject` 清单从 `messages[0]` 迁至尾部轮次消息（更新 `_is_real_user_turn()`）保 Prompt Cache<br>• `/` 默认进 `/workbench`（顶部切治理台 6 页）、折叠 Pre-SSO 权限/基准日期条、`vitest` 单测接入 `verify.py`/CI<br>• *（遵循最小代码原则，`skills/` 技能库与 `load_skill` 暂缓，待真实复用场景出现时按需补齐）* | 零 JS formatter/XSS 风险；不可加列自动禁切饼图/堆叠图；切图零 LLM 往返；历史报告永久完整定格；44 题 `dev_tuning` 零退化；`verify.py`（含 `vitest`）全绿 |
| **Spec D** | 深度分析报告 + HITL 长时暂停 + 独立卷宗裁判（极简 3 核心） | • `DeepPolicy`（`max_steps=25`、`max_sql_retries=5`）+ 同会话尾部 `turn_context` 动态模式指令保 `messages[0]` Prompt Cache<br>• `ask_user` 工具（仅深度模式挂载，AI 自主按需触发、单轮最多问 1 次）+ `rev_0008` `agent_sessions.pending_ask` 长时暂停恢复与「取消本次分析」接口<br>• 独立干净卷宗 `Self-Judge`（`llm/chat.py` 补 `tool_choice` 走 Function Calling `submit_judge_verdict`，不传小 `max_tokens` 防思考模型截断、卷宗 3 按「图表引用对象 → 上游父对象 → 最新倒序」防尾截断，网关 3 次网络重试 + 1 次格式重试；`high` 硬错打回主大脑返工 1 轮≤5 步可重跑 SQL/换图/改字，`medium` 挂报告底部提示，故障降级保留报告并明示；结果落 `agent_turns.judge_review` 永久保留）<br>• 工作台前端删去「生成可视化报告」勾选框，改为 `[极速问数 \| 深度分析]` 二选一 + AI 自主决定是否调画图工具（极速不调不强弹右栏，44 题评测显式关闭画图锁死零回归）<br>• *（遵循最小代码原则，偏好记忆、业务事件日历、独立审计表、点踩回流、自动 `IntentRouter` 与 L3 自动评测框架均延后按需立项）* | `verify.py`（含 `vitest`）全绿；`dev_tuning` 24 题回归无退化；浏览器端到端走查通过（含真重启后端后 `waiting_user` 原位续跑与 `Self-Judge` 正式审稿/提示展示） |

---

## 七、核心设计 Q&A（问答记录，Q1–Q37）

> 本节按设计讨论脉络记录关键问答，**只用大白话讲清“为什么这么选、放弃了什么、边界在哪里”**；机制细节以正文为准。

### Q1：为什么好多生产级产品都自己手写 Agent Loop？LangGraph 的优势在哪？面试 JD 也写着 LangGraph 怎么权衡？

- **为什么生产级头部 Agent（如 Claude Code、Cursor、Codex、Cappy）偏爱手写 Loop**：核心 ReAct 循环本质上只有几十行代码，真正决定成败的全在周围的“脏活”（Prompt、两级上下文瘦身、工具 40 行截断、崩溃 `interrupted` 归一、业务审计表）。把最核心的循环交给框架省不了多少代码，却容易被迫同时维护“框架私有存档表”和“业务聊天记录表”两套状态（双写撕裂），还带来黑盒排错和版本升级成本。
- **LangGraph 真正的主场**：不是单大脑自由探索，而是**多步骤固定条件工作流**（如 15 个节点、多条并行分支汇合、退回重做）+ **跨天人工审批** + **可视化流程图/时间旅行调试**。
- **面试视角取舍**：DataPilot 选极简自研异步循环（D2）是工程最优解；面试时讲透“理解 LangGraph 的 `StateGraph` / Checkpointer / `interrupt()` 机制，但评估后刻意用自研薄循环规避双写撕裂与黑盒，并等价实现了 PG 持久化、暂停恢复与 `interrupted` 归一”，含金量高于单纯调框架 API。

### Q2：“多步骤固定流程 + 长时人工暂停恢复 + 可视化状态机”具体指什么？手写循环不能做到长时暂停恢复吗？

- **举例（合同风控审批流）**：`① 抽条款 -> ② 并行查法务库/财务库 -> ③ 金额 > 10 万等法务总监 3 天后人工审批 -> ④ 驳回打回 ①，通过则 ⑤ 归档`。服务这 3 天里可能重启多次，总监点同意后要从 ③ 接着跑，不重跑 ①②。这就是多步骤固定流程 + 长时暂停恢复；把这些节点画成可查看每步快照的流程图就是可视化状态机。
- **手写循环 100% 也能做长时暂停恢复**：在单主大脑循环里只需 3 步——AI 调 `ask_user` 时把 `messages`、已产出 `DataObject`、`pending_ask`（含 `tool_call_id`）和 `status="waiting_user"` 存进 PG 并结束请求；放 3 天重启多少次都不丢；用户回复后把回答作为对应 `tool_call_id` 的回执接在后面继续跑 `while` 循环。只有在“十几节点 + 多并行分支汇合”时，框架托管图状态才真正更省事。

### Q3：上下文超过 60% 就做全量总结会不会太早？业界一线怎么做的？

- **结论**：放到今天主流 128K–1M 窗口的模型下，**一到 60% 就调 LLM 做整段总结确实太早**——不仅浪费费用，还会打断 Prompt Cache 缓存让首字耗时翻倍。
- **业界主流做法（两级渐进瘦身）**：先封顶务实的有效工作上限（如 `min(model_window, 128_000)`，防长上下文注意力稀释 Context Rot 与账单飙升）；**第 1 级（~60%，零 LLM 成本）**只把几轮前已用完的旧工具大返回值折叠成 1 行索引指针，保留口径和近期详情；**第 2 级（~80%，如 Claude Code 的触发线）**才调 `Fast` 模型将早期轮次压缩成结构化摘要，且保护存活 `DataObject` 血缘永不裁掉（详见 2.4 节）。

### Q4：进程崩了把半截工具调用归一成 `interrupted` 防报 HTTP 400 是什么意思？为什么不直接删掉那条消息？

- **为什么会报 HTTP 400**：OpenAI / Claude / Gemini 的 Tool Calling 协议强校验——只要历史里有 `assistant` 消息发起了 `tool_calls: [{id: "call_123"}]`，后面必须紧跟配对的 `role="tool", tool_call_id="call_123"` 回执。如果刚发起调用就断电重启，下次用户发新消息直接透传历史，接口会永远拒收报 HTTP 400，整条会话彻底锁死。
- **为什么补 `interrupted` 既修好协议又不丢成果**：补一条 `{"role": "tool", "tool_call_id": "call_123", "content": "{\"status\": \"interrupted\", ...}"}` 既闭合了协议校验，又让模型清醒知道“上次中断没拿到数、需按需重试”。不直接删整条 `assistant` 消息是因为模型可能一次并发调用 `call_1`（已完成落盘）和 `call_2`（中断），只给未闭合的 `call_2` 补回执可以保住 `call_1` 的成果并保留完整审计轨迹。

### Q5：`Not-in-View` 防盲猜表（视野白名单）是干嘛的？

- **大白话**：**闭卷考试里，只允许 AI 引用亲手翻开看过的书页，禁止它凭训练记忆瞎猜表名和列名。**
- 没有它时，AI 可能跳过语义层直接瞎写 SQL 查已废弃旧表（如 `google_ads_customer_account_mapping`）或凭空编列名（如 `cost_usd`）。启用后，会话初始白名单为空，每调一次 `retrieve_context` / `expand_table` 才把已通过权限与漂移过滤的表/列合并进 `GuardrailContext`，写 SQL 时护栏 AST 逐一核对，未见过即打回（`table_not_in_view` / `column_not_in_view`）。*（三个增量合并方法 `from_retrieval` / `merge_retrieval` / `merge_expand` 的具体代码说明见 [11-dev-engineering-qa.md](./11-dev-engineering-qa.md) Q26。）*

### Q6：为什么放弃“固定 Pre-Hook 检索”改用纯工具驱动 Agentic RAG？后续引入 Jev 做意图识别是否精准又省钱？

- **放弃固定 Pre-Hook 的原因**：不管用户说什么都硬跑一次 `retrieve_context(原话)` 像传统固定流程 RAG——遇到闲聊（“你好”）白调检索，遇到多轮追问（“那只看美区呢？”）直接拿 6 个字去搜还会捞出一堆噪音。改成纯工具驱动 Agentic RAG（D4）后，闲聊 0 工具直答，查数和追问由主大脑自主改写干净搜索词再去检索，还能完整复用 Prompt Cache。
- **Jev 的定位与边界**：Jev（TypeSafe AI 的“System One”决策模型）不生成废话文本，只对封闭候选集做约 `70~500ms` 极速分类并输出校准后的真实置信度，支持自然语言 `criteria` 读懂否定句与业务边界条件，非常便宜精准。但它**不做文本改写**（多轮追问仍需主大脑补全），且为防锁定单一云厂商，Spec A 不强绑定它，而是在 Spec D 预留可插拔 `IntentRouter` 接口（>90% 置信度直通、60%–90% 回落主大脑），按需零改动挂接（详见 4.3 节）。

### Q7：0-Token 数字核查具体流程是什么？1,000 行明细被加工成报表后怎么溯源？能力边界在哪？

- **关键前提**：AI 绝不允许对着 1,000 行明细“人肉心算”（最多只看前 40 行预览）。一切汇总、分组、同比环比必须先由 SQL / DuckDB 算成汇总结果表 `DataObject`（如 `obj_2` = 3 行分国家汇总表）。
- **4 步核查（~5ms、0 Token）**：① 从本轮所有 `DataObject` 构建“合法数字池”（原值 + 格式变体 + 按可加性约束的轻量一阶派生）；② 从 AI 最终正文抽取业务数字（跳过日期/ID/`D6` 等标签）；③ 逐一比对（允许舍入容差），抓到未溯源数字（如顺口预测“下周涨到 65%”）；④ 打回自纠 1 次，仍不符则确定性降级（无成功结果拒答，有结果吐精确格式化实查表）。
- **能力边界**：100% 管住“瞎编/抄错/乱心算”，管不了“SQL 公式写错但 AI 老实照抄”——后者交由语义层认证公式、SQL 护栏、评测集与 `Self-Judge` 把关（详见第三章）。

### Q8：0-Token 的轻量一阶派生算子是固定写死的吗？不可加指标怎么办？超过 50 行的表两行差值怎么算？

- **是固定写死的 6 个极简算子**：原值、`SUM`、`AVG`、`MIN/MAX`、单行占比（`x/SUM`）、差值/涨跌幅——覆盖了写总结时 95% 的顺口算术，同时绝不开放任意两两加减乘除（防池子爆炸让瞎编数碰巧蒙混过关）。复杂计算必须写进 SQL / DuckDB 变成结果表新列。
- **不可加指标必须分级隔离**：早期若一视同仁对所有列算 `SUM / AVG`，会把“两国 ROI 求平均”当合法数放过。因此定稿改为**严格按三态可加性分级**——`non_additive`（ROI/CTR/LTV/留存等）**严禁**放行 `SUM / AVG / 占比`，`semi_additive` 严禁跨时间 `SUM / 占比`，探索列保守处理（详见 3.3 节）。
- **大于 50 行的表**：两两配对会产生上百万组合直接废掉防幻觉，因此 `>50` 行时只算 3 组 `O(N)` 有意义配对——**相邻两行**、**首尾两行**、**最大最小极差**。

### Q9：怎么知道上游 `obj_1` 里某列（如 `d6_roi`）是 `non_additive`（不可加）？

- **不是靠猜列名，而是靠 4 层确定性来源**：① 官方指标读语义层 `metric.additivity`；② 原表物理列读 `col_asset.additivity`；③ 临时衍生列解析 SQL AST（含除法 `/`、`AVG()`、`COUNT(DISTINCT)` 自动标 `"non_additive"`，纯 `SUM(可加)/COUNT(*)` 标 `"additive"`）；④ 复杂表达式保守标 `None`。
- **代码落地备忘**：当前仓库的 `ColumnDisplayMeta`（[src/datapilot/data/guardrails/models.py](../src/datapilot/data/guardrails/models.py)）尚未透传 `additivity` 字段，Spec A 需顺手补齐并在 [translator.py](../src/datapilot/data/guardrails/translator.py) 中按上述 4 层填充，即可同时服务 0-Token 核查、DuckDB 护栏与前端图表资格矩阵（详见 3.2 节）。

### Q10：执行 DuckDB SQL 时有没有护栏和白名单？重起英文别名会不会扔给前端？`obj_3` 表头清单从哪来？

- **有 4 道专属护栏**（与数仓护栏上下游接力，详见 4.2 节）：`sqlglot(read="duckdb")` 只读 AST 闸（禁 `COPY/ATTACH/INSTALL/read_*`）、`obj_id` 对象白名单闸、`enable_external_access=false` 内存/线程/超时物理锁、以及跨对象可加性防呆闸。
- **不会乱扔丑英文，表头清单沿 AST 三层继承**：① 透传或同列聚合（如 `SUM(a.cost) AS total_cost`）100% 自动继承上游 `obj_1`/`obj_2` 的中文名、单位、`additivity`、脱敏状态与值锚点；② 别名命中官方指标代号自动套用语义层官方元信息；③ 全新临时衍生列强制标 `source_kind="derived"` 与黄标 `lane="yellow"`（**防过一遍 DuckDB 洗白成绿标**），展示名按「工具参数 `column_labels` > SQL 中文别名 > 原列名兜底」取值。

### Q11：`DataObjectMeta` 的各个字段是干嘛的？`AgentEvent` 为什么不区分 `user / system / assistant`？

- **`DataObjectMeta` 是贴在每箱查询结果外面的“轻量物流面单”**：`obj_id`（箱号如 `obj_1`）、`sql`（审计与溯源用）、`columns`（表头清单，供 0-Token 核查与前端图表资格矩阵使用）、`row_count`（实际总行数）、`lane`（绿/黄车道标签）、`parquet_uri`（Spec A 为 `None`，Spec B 填不可变 Parquet 路径）、`parent_obj_ids`（上游血缘，如 `obj_3` 来自 `("obj_1", "obj_2")`）。
- **`AgentEvent` 不区分 `user/system/assistant` 是因为分工不同**：`ChatMessage` 才是发给大模型看的完整对话本（严格区分 4 种角色）；`AgentEvent`（`thinking`/`tool_start`/`tool_result`/`final`）只负责给前端和终端播报进度，防止内部 `system` 提示词和冗长 JSON 裸露给前端用户（详见 2.1 节）。

### Q12：业界怎么评测 Data Agent、有哪些公开评测集？为什么拆“模拟卷”和“高考卷”，严禁谁偷看、两边有啥区别？

- **公开权威评测集演进**：早期学术小表 **Spider 1.0**（已基本饱和）-> 带脏数据与外部业务规则、强调执行准确率（EX）和交互澄清的 **BIRD / BIRD-Interact** -> 当前企业级靶场 **Spider 2.0**（千列云数仓 + dbt 多步探索，拉开差距主要靠 Agent 框架与护栏）、**LiveSQLBench**（动态防背题 + 测业务口径漂移）、**DABstep**（真实支付多步业务分析），以及偏 Python 建模的 **InfiAgent-DABench / DSBench**。
- **生产级共识**：公开榜单只用于横向挑模型底座；企业真实落地必须建自己的**私有业务黄金集**，围绕「EX 准确率 + `pass^k` 稳定性、分环节归因、安全与拒答红队、L3 深度报告裁判」4 维度和「双集隔离、翻转账本、线上坏例回流」3 铁律开展。
- **“模拟卷” vs “高考卷”严禁谁偷看与真实区别**：不是禁止人阅读文件，而是**严禁开发者或 Agent 在调 Prompt、补规则、加黄金案例时盯着 `heldout_golden` 错题打补丁刷分（防透题过拟合）**。虽然两边都考投放业务、提问口吻相似，但内部做了 3 层严格隔离：**时间段隔离**（`dev` Q1–Q3 vs `heldout` Q3–Q4）、**项目隔离**（`dev` 1/2/3 vs `heldout` 4/5/6）、**隐藏边界坑互补**（如项目 6 无目标配置默认 `target_roi=1.0`、12 月底未成熟队列 D6 归零、城市脏行/停用项目过滤、`slot_daily` 缺国家维度拒答）。

### Q13：`build_system_prompt` 把工具名写死、限制“1~2 条 SQL”并在 Prompt 里堆很多 SQL 规则好不好？深度分析怎么办？

- **工具名不该写死在 Prompt 正文**：虽然 Spec A 只有 4 个固定工具，但后续 Spec B/C/D 会按角色和场景动态增减工具（如 `run_python_duckdb`、`render_chart`、`ask_user`）。正确做法是把单个工具的用法写回各自的 `ToolDefinition.description`，`build_system_prompt` 按**本次实际挂载的 `tools` 列表动态渲染**可用工具清单，未挂载的工具绝不出现在 Prompt 中。
- **“1~2 条 SQL”只适用于快问快答，绝不能锁死深度分析**：在快问快答（`mode="fast"`，`FastPolicy`）下约束 1~2 条精准 SQL 能把单轮耗时从 ~53s 压到 ~34s；但到了深度分析/归因报告（`mode="deep"`，Spec D `DeepPolicy`），AI 必须分步下钻与多维对比。因此查数节奏必须绑定 `Policy.mode` 动态切换，而非全局写死。
- **Prompt 保持精简，安全靠硬护栏而非“千行 Prompt”**：禁 `SELECT *`、禁写操作、防扇出等安全红线已有底层 AST 硬护栏 100% 兜底，Prompt 中只留高杠杆通用原则减少重试即可，严禁为了迎合个别评测题输出格式（如 `period_no` 序号列）往全局 Prompt 塞补丁。

### Q14：根据评测集错题做校准修复时，怎么判断是“通用修复”还是“过拟合”？

- **用 Spec A 实库校准做对照体检**：
  - **纯通用工程修复（零过拟合）**：① 修复 Gemini 3/4 `extra_content.google.thought_signature` 丢失导致的第 2 轮 HTTP 400；② 修复 0-Token 脱敏正则 `\*{2,}` 误切 Markdown 加粗数字（如 `**\$55,621.74**` 被切成 `621`）的真 Bug；③ 对超长宽表 `reference_sql` 做头尾保留压缩，防 8,000 字符上限截断尾部 `_179` 与外层 `SELECT`。
  - **需剔除的轻度过拟合**：曾临时在 Prompt 里加上“按期查询输出 `period_no` 序号列”以匹配 `dev_l1_02` 金标格式——业务上已有起止日期列，该补丁属迎合单题格式，自检后已从 `prompts.py` 清除。
- **用 `heldout_golden` 盲测做“照妖镜”**：只基于 `dev_tuning` 排查，绝不偷看或针对 `heldout_golden` 调参；若盲测在安全 L2、检索与 0-Token 均保持 100% 且 L1 稳住高分，说明修复确实提升了真实泛化能力。

### Q15：0-Token 数字核查到底拦截的是哪部分数据？是拦前端表格还是 AI 的话？正则能防住所有自然语言例子吗？

- **拦截对象非常明确**：**只拦截大模型自己写的自然语言结论正文（`answer`）**，**绝不拦截** SQL 从数仓查出来的真实数据表。恰恰相反，SQL 查出来的 `DataObject` 既是未来前端表格/图表组件直接渲染的原生真数据，也是 0-Token 核查拿来对账的“标准答案尺子”。
- **纯正则绝对不可能穷举所有自然语言例子**，它有两类天然盲区：① **会误杀部分真话**（如口径解释里出现非 10 的幂常数 `1.1` 或 `"4 个维度"`）；② **抓不到“语义张冠李戴”**（如 SQL 查出项目 1=200、项目 2=300，AI 嘴瓢把两数互换，或把点击数 500 写成 \$500）。
- **为什么仍要保留 + 怎么治本**：因为两类错误代价极不对称——漏报假数字会导致错误决策，而误杀只触发 1 次自纠或退回直接展示精确实查表（用户仍看到 100% 真数）。同时严禁无限叠复杂正则追赶自然语言，而是靠三层架构分工治本：**Spec A 0-Token 5ms 守住硬幻觉底线 → Spec C 前端直出真表与 `ChartSpec`、AI 只写短结论 → Spec D 异构 `Self-Judge` 抓语义错配与归因逻辑**。

### Q16：如果 AI 根据已有指标做预测或假设模拟（如预测下周花费），0-Token 也不允许吗？

- **不允许“大模型用嘴心算 / 拍脑袋编预测数”**：大模型算术不可靠、口径不可审计，一旦放行无工具依据的数字，预测和胡编之间就没有边界，0-Token 防线会直接失效。
- **完全允许“工具算预测 + AI 解释假设”**：简单外推直接写进 SQL 算出探索列（自动打黄标），复杂时间序列拟合、留存预测或 What-If 模拟在 Spec B/D 交给无网络 Python + DuckDB 沙箱算出新的派生 `DataObject`（带 `parent_obj_ids` 血缘与预测口径标注）。这样数字 100% 精确可复现、0-Token 天然放行，前端还能用实线（实测）与虚线（预测）清晰区分。

### Q17：Agent Loop 里的“总步数 `>= 12`”指什么？每一步对应一次完整的 `while` 循环吗？会不会太少？

- **是的，1 步 = 1 次完整的 `while True` 循环 = 调 1 次大模型**（见 [runner.py](../src/datapilot/agent/runner.py)）：
  - 若模型本次返回了 `tool_calls`，循环会执行完这轮工具、把结果塞进对话本，然后 `continue` 进入下一步；
  - 若模型直接返回最终文本且通过 0-Token 核查，才 `break` 退出循环。
  - 典型查数链路只需 **3~5 步**（第 1 步检索 → 第 2 步可选翻书 → 第 3 步跑 SQL → 第 4 步写回答），就算中途 SQL 报错自愈 2 次 + 核查重答 1 次也仅 7 步。
- **不会太少，且支持按模式外置切换**：对 `mode="fast"` 快问快答，12 步留足余量又能止损死循环；对未来 Spec D 深度分析，外置配置 `Policy` 可直接切 `mode="deep"` 并放宽至 `max_steps=30`，循环内核零改动。

### Q18：AI 一次会并发调用多个工具吗？执行到一半触发硬刹车时，为什么只给后面的兄弟补 `interrupted`？

- **AI 会在同一次回复里一次喊多个工具**（Parallel Tool Calling，如同时调用 `expand_table(表A)` 与 `expand_table(表B)`）。目前协议层完整接住全部 `tool_calls`，执行层采用串行逐个跑（保证白名单合并顺序、即时刹车与 `obj_1/obj_2` 编号确定性；未来深度分析可对只读工具升级受限并发）。
- **不是“同一次 `tool_call_id`”，也不是“一个失败全部标失败”**：同批多个调用各自拥有独立的 `tool_call_id`（如 `call_1`、`call_2`）。若 `call_1` 执行完触发硬刹车（例如累计 SQL 失败超上限），`call_1` 会**保留其真实的报错回执**；排在后面尚未执行的 `call_2` 不能再跑，但为满足 LLM 接口“每个 `tool_call_id` 必有配对 `role="tool"` 回执”的强校验、防止下一轮报 HTTP 400，代码会给未执行的 `call_2` 补插一条 `status="interrupted"` 合成回执。

### Q19：20,000 字符安全截断和 60% 上下文折叠有什么区别？“多旧算旧”怎么判定？超长参考 SQL 怎么压缩才不误导模型？

- **20,000 字符不是整段对话的总上限，而是“单次单个工具返回值”的上限**：总对话窗口由 `DATAPILOT_LLM_CONTEXT_WINDOW`（默认 `128,000` Token）控制，好比大书包；`20,000` 字符（由原 `8,000` 调优放宽，约 6~8K Token，保证 40 行 12~15 列中宽表不被腰斩）是单次装进来的**单份查表/检索结果**厚度上限。截断按全仓 4 工具共用的淘汰优先级（`verified_queries` → `catalog` → `fallback_join_paths` → 折半 `preview_display_rows` → 折半 `joins`/`value_anchors`/`metrics`/`tables`，死保 `rules`、`columns` 与报错信息）“剥洋葱”瘦身，极端兜底套合法 JSON 外壳，**100% 保证不切坏 JSON 语法**。
- **60% 折叠的“旧”用保护名单排除法判定**：总上下文不到 60% 时一字不动；超过 60% 时，死保 5 类消息（全部 `system/user/assistant`、最新 1 次检索、最新 1 次翻书、最新 1 次成功 SQL 摘要、刚跑完本轮的全部工具回执），将其余历史大体积 `role="tool"` 从最早往后逐条替换成 1 行索引指针，总 Token 一回落到 60% 以下立即停手。
- **超长参考 SQL 两阶段语义压缩（`_compress_sql_for_llm`，阈值 `3,000` 字符）**：针对 180 列宽表复合指标的 `reference_sql`（如 `dazheng_roi` 原长 `15,326` 字），早期 1,200 字按字数硬切容易把中间的 `AS rev_6,` 与标识符切碎。优化后：**第 1 阶段**先将长度 `>= 10` 的连续递增编号列加法链折叠成可读注释（`/* ... same pattern for indices 2..178 ... */`），`0..6` 等短链、起始 `_0/_1`、尾部 `_179` 与外层 `SELECT` 100% 完整保留；**第 2 阶段**仅在折叠后仍超 `3,000` 字时才做词边界对齐的头尾截断。

### Q20：纯正则 0-Token 核查容易误拦怎么办？为什么升级为“高危硬拦 + 常规软标不删文”的分级护栏？

- **痛点直面**：纯正则不可能穷举所有自然语言写法（例如不带年份短日期 `06-15`、“2 个核心市场”）。如果每次正则误拦都在二次失败后直接**删除整段 AI 分析文字**换一张冷冰冰的裸表，日常分析体验会非常生硬。
- **定稿分级策略（[grounding.py](../src/datapilot/agent/grounding.py) + [runner.py](../src/datapilot/agent/runner.py)）**：
  1. **过滤降噪**：补齐 `06-15` / `06/16` 短日期跳过规则，且不再对 `< 100` 且无货币/小数/百分号/千分位的孤立小整数（如“1 个异常日”）瞎较真；
  2. **高危硬拦（`hard_block`，误拦率近乎 0%）**：仅对两类真幻觉强硬删文降级——① **0 次查库却输出高危业务 KPI**（金额/小数/百分比/大数）；② 命中已知 **不可加列（`non_additive`）`SUM`/`AVG` 或半可加列跨行 `SUM` 的算术毒丸黑名单**（且排除与他列真值巧合相等的情况）；
  3. **常规软标（`soft_warn`，绝不误杀好文案）**：当本轮已有真实 `DataObject` 且未命中毒丸时，首次仍静默提醒自纠 1 次；二次若仍有未自动匹配的高危数字，**完整保留 AI 分析正文**，并在文末附加温和的「数据核对提示 + 本轮实查精确结果表」，同时记录 `grounding_severity="soft_warn"` 供评测与埋点追踪。

### Q21：系统是怎么知道模型上下文窗口大小的？为什么取消 `min(model_window, 128_000)` 硬封顶？

- **OpenAI 兼容 Chat Completions API 并不返回模型窗口大小**（接口只返回本次请求的 `usage.prompt_tokens` / `completion_tokens`）。因此系统是从环境变量 `DATAPILOT_LLM_CONTEXT_WINDOW` 读取窗口大小的，未配置时默认给保守安全的 `128,000` Token（足够覆盖 15~20 万汉字，单题实测平均仅用 1.5 万~2.5 万 Token，同时避开 200K 以上云端计费翻倍与注意力稀释 Context Rot）。
- **取消隐藏硬封顶的原因**：早期 `effective_context_limit()` 写死了 `min(model_window, 128_000)`，导致开发者在 `.env` 显式配置 `DATAPILOT_LLM_CONTEXT_WINDOW=200000` 时静默失效。现已调整为**默认 `128,000` 保安全，显式调大或调小均直接按配置生效**（仅保留下限 `>= 1024` 与可选 `hard_cap` 参数），配置行为 100% 透明可预期。

### Q22：数仓拉数“硬顶 1,000 行”是什么意思？为什么不能无限分批拉完？什么叫“多试探 1 行（`LIMIT max_rows+1`）”？AI 自己写 `LIMIT 20` 怎么算？撞顶会不会扣 SQL 重试次数？

- **“硬顶 1,000 行”不是指表只能有 1,000 行**：SQL 在数仓里扫描几十万行再 `GROUP BY` 汇总成 20 行完全不受限；受限的是“SQL 跑完后拉回到 Python 进程内存里的结果行数”。Spec A 阶段 [adapters/base.py](../src/datapilot/data/adapters/base.py) 写死了 `1 <= max_rows <= 1000`（默认 `500`）且只调用了 1 次 `cursor.fetchmany(max_rows)`（没有循环分批），超出部分直接静默丢弃且没有截断标记。如果下游 DuckDB 拿着被悄悄砍掉后半截的表去算 `SUM(cost)`，就会算出“漏掉大半数据却仍能通过 0-Token 核查”的假总数。
- **为什么要限死总上限（默认可配 `10,000` 行），而不能无限分批拉完**：DataPilot 是问数分析助手，重聚合必须在 Doris/MySQL 数仓里用 `GROUP BY` 完成，不能把 Python 变成“二道数仓”。如果 AI 忘写 `GROUP BY` 误查 300 万行明细，无限拉取会把数仓网络堵死、撑爆磁盘并卡死几十秒；设上限 `10,000` 行（日常按国家/渠道/广告计划汇总绰绰有余）能瞬间刹停并逼 AI 回数仓补 `GROUP BY`。
- **什么叫“多试探 1 行”**：就像最多装 10,000 个苹果的篮子装满后，你分不清树上是刚好 10,000 个还是后面还有 3 万个——只要再多摸第 10,001 个就能 100% 确认。具体做法不是写死给 AI 看，而是适配器在执行前按可配置上限 `max_rows`（默认 `10000`）在 AST 最外层自动补 `LIMIT max_rows + 1`（即 `10001`）：
  - 实际回来 ≤ 10,000 行 → 说明全量已拿完 → **`is_truncated = False`**；
  - 实际回来 10,001 行 → 扔掉第 10,001 行不存，同时标 **`is_truncated = True`**（已截断）。
- **AI 自己写了 `LIMIT 20`（≤ `10,000`）怎么处理**：原样保留 `LIMIT 20` 不改写，结果最多 20 行 → **`is_truncated = False`**。因为用户要“花费 Top 20 并算这 20 个内部占比”时，这 20 行就是完整符合业务意图的结果；`is_truncated` 只表示“被系统安全天花板强行砍断”，绝不干扰业务自己的小 `LIMIT`。
- **撞顶会不会打回、扣不扣 `sql_failures`（最多 3 次）**：
  - `run_warehouse_sql` 拉满 10,000 行并标 `is_truncated = True` 本身是**查询成功（`status="ok"`）**，**不扣**重试次数（如果用户只是看明细抽样，AI 直接展示前 40 行并说明已截断即可）；
  - 只有当 AI 明知 `obj_1` 已被截断，仍强行把它送进 `run_duckdb_sql` 做二次汇总时，DuckDB 护栏才硬拦截拒算，此时算 1 次护栏拦截（`sql_failures += 1`），倒逼 AI 回数仓补 `GROUP BY`。

### Q23：为什么要把结果存成 Parquet（重查数仓真的更贵吗）？怎么防文件名冲突？为什么不做 SQL 去重缓存？`created_at` 与 `watermark_date` 能互比吗？为什么放弃 `[STALE]` 软标签改为直接失效，且 TTL 默认 24 小时？

- **说大实话——为什么要存 Parquet**：对 58 万行小 MySQL 单表查询，重查数仓并不贵，**这不是建 Parquet 的主因**。真正刚需是 3 件事：① **跨数据源（MySQL + Doris）或双事实表防扇出拼接**，数仓里写不出一条 SQL，必须先各自落 `obj_1.parquet` / `obj_2.parquet` 再进 DuckDB 拼；② **生产级亿级 Doris 宽表连环追问减压**（单次 5~20 秒），同会话反复排序/算占比免重扫大表；③ **Spec C 前端切图/导出零重查数仓、零调大模型**。
- **怎么存才绝对不冲突**：本地目录（抽象 `ParquetStore` 协议方便日后换共享盘）按 `session_id` 分目录 + 会话内严格递增不可变编号，写入时先写 `.tmp` 再原子重命名，读取时强校验 `(session_id, obj_id)` 防目录穿越：
  ```text
  .datapilot_data/parquet/
  |-- sess_8f3a1c.../
  |   |-- obj_1.parquet   (第1轮数仓结果，永不覆盖)
  |   |-- obj_2.parquet   (第1轮DuckDB拼接结果)
  |   `-- obj_3.parquet   (第2轮新查结果，递增不撞车)
  `-- sess_9b2e4d.../
      `-- obj_1.parquet
  ```
- **为什么故意不做“相同 SQL 跨查询去重缓存”**：① **防权限串号（安全红线）**——张三与李四跑同一条 SQL 但行级权限 RLS 不同，混用缓存极易泄密；② 同会话内 AI 能看到已有 `obj_1` 清单，本来就能直接用 DuckDB 复用；③ Zstd 压缩 1 万行仅 0.2~1 MB 且很快自动清理，不做复杂去重避免过度工程。
- **`created_at` 和 `watermark_date` 没有可比性，只能同维度各自前后比对**：今天 `06-16` 查 T+1 表，水位线本来就是 `06-15`，拿它俩互比毫无意义。正确比法是：① **旧水位线 vs 新水位线**（落盘时记下 `warehouse_table_states.watermark_date` 快照如 `06-14`，续聊时查 PG 发现最新涨成 `06-15`，说明底表真更新了）；② **旧查询日期 vs 今天日期**（给没配水位线的表兜底，跨自然日即判定过时）。
- **为什么弃用 `[STALE]` 软标签、直接判失效并清理**：留着旧文件只贴 `[STALE]` 提醒，既多维护一种半死不活状态，又怕 AI 忽略警告偷懒拿昨天的旧数糊弄用户；而昨天的文字结论本来就保存在 PG 聊天记录里。改为**只要超 TTL / 跨自然日 / 底表水位线变化，直接判失效并清理（禁止 DuckDB 复用）**，更干净且零误用风险。
- **为什么 TTL 默认 24 小时（可配 `DATAPILOT_PARQUET_TTL_HOURS`）**：贴合企业白天问数节奏（上午查数、下午开完会续聊文件还在；隔夜跨自然日本身就会失效），且空间可控（100 人每人每天 50 轮×2 文件按 100KB 均算约 ~1GB/天）；清理靠“启动/写入顺手惰性清 + 巡检/CLI 兜底”双保险，不强依赖后台定时器。

### Q24：用具体数据举例说明什么是“半可加（`semi_additive`）”指标？什么是 DuckDB 的“物理沙箱”（和 SQL 语法检查有什么区别）？

- **一张 4 行数据表看懂三种可加性**：

  | 日期 | 国家 | 当日花费（**完全可加**） | 账户剩余预算（**半可加**） | ROI（**不可加**） |
  | :--- | :--- | :---: | :---: | :---: |
  | 6月1日 | 美国 | 100 元 | 1,000 元 | 2.0 |
  | 6月1日 | 日本 | 200 元 | 500 元 | 1.0 |
  | 6月2日 | 美国 | 150 元 | 850 元 | 1.5 |
  | 6月2日 | 日本 | 180 元 | 320 元 | 1.2 |

  - **完全可加（花费）**：跨国家加对（`100+200=300`），跨日期加也对（`100+150=250`）。
  - **不可加（ROI/CTR/客单价）**：怎么加都错。
  - **半可加（账户余额 / 仓库库存 / 日活 DAU）**：“一半能加、一半不能加”——6月1日同一天跨国家求和（`1,000+500=1,500`）是**对的**；但把美国 6月1日余额和 6月2日余额加起来（`1,000+850=1,850`）是**大错特错**（钱包里其实只剩 850 元）。因为扁平 `obj_1.parquet` 里难 100% 保证 AI 不跨日期求和，Spec B 定稿在 DuckDB 护栏中对 `non_additive` 的 `SUM/AVG` 和 `semi_additive` 的 `SUM` **一律硬拦截**，逼 AI 只看单日或回数仓按准确口径重算。
- **什么是“物理沙箱”（防贼进屋双保险）**：
  - **AST 语法检查 = 门口保安搜包**：执行前拦掉 `COPY TO`、`ATTACH`、`read_csv`、`httpfs` 等危险 SQL 文本。
  - **物理沙箱 = 屋里断网、焊死门窗、限时限电**：万一出现冷门写法绕过语法检查，DuckDB 引擎运行时自身也锁死了 4 道硬底线：① 每次新建纯内存库 `:memory:`，用完 `close()` 销毁；② 先由 Python 用 `pyarrow.parquet.read_table()` 读取校验过的白名单文件并 `conn.register("obj_1", table)`，随后**立刻锁死 `enable_external_access = false`**（从 C++ 引擎底层彻底禁止读盘/写盘/联网，也避免懒加载 `VIEW read_parquet` 报错）；③ **`lock_configuration = true`**（禁止 SQL 再 `SET` 把开关重新打开）；④ 限死 `memory_limit`、`threads`、`max_temp_directory_size = '0B'`，并用工作线程 + 看门狗 `conn.interrupt()` 强杀超时查询（Python DuckDB 无 `SET query_timeout`）。

### Q25：空结果 3 级动态探针原本怎么工作？为什么评估 ROI 后 Spec B 决定砍掉它？AI 真会写 `SELECT NULL` 吗？补齐“纯聚合全空”识别会强制 AI 重查吗？

- **原本 3 级探针怎么工作（0 向量检索、0 大模型，纯数仓轻量小 SQL）**：假设 AI 查 `WHERE dt = '2026-07-01' AND country = 'JP' AND channel = 'TikTok'` 返回空，探针自动拆条件跑案：① 第 1 级逐个条件跑 `SELECT 1 ... LIMIT 1`，揪出是 `dt` 和 `channel` 筛空（`JP` 本身有数）；② 第 2 级对第 1 级揪出来的筛空文本条件跑 `LOWER(TRIM(CAST(channel AS CHAR))) = 'tiktok'` 抓大小写/脏空格；③ 第 3 级查日期 `[MIN, MAX]`（如发现表只更新到 `06-30`）和非敏感列最多 10 个 `DISTINCT` 样本（如发现库里叫 `'tiktok_ads'`）。
- **为什么重新评估 ROI 后 Spec B 决定砍掉重型 3 级探针**：① 论文（NVIDIA Auto-Ontology）是裸库直连，而 DataPilot 语义层**已经有免费的 `ValueAnchorAsset` 离线模糊匹配和 `watermark_date` 水位线提示**；② 真遇长尾脏值，AI 自己也能发一条 `SELECT DISTINCT ... LIMIT 10` 核实；③ 要在不扫 1.89 亿行全表、保 RLS、跳敏感列、兼容 MySQL/Doris 方言的前提下生成动态探测 SQL，需多写 **300~500 行高风险代码**，而我们 44 题实库评测里 **0 道错题**依赖它。遵循最小代码原则，暂不预写，待线上出现真实高频痛点再按坏例补上。
- **为什么保留 ~15 行反 `SELECT NULL` / 纯常量 SQL 硬拦**：① 顶级大模型查空后确实会在真实评测里偶尔写出 `SELECT NULL AS total_cost` 或 `SELECT 0 AS cost` 企图交出一张“非空表”；② 更重要的是防用户诱导注入 `SELECT 9999999 AS profit` 伪造带绿道认证的官方数据对象。只用 ~15 行 AST 校验要求必须读至少一个真实业务表物理列（或 `COUNT(*)`），零成本封死漏洞。
- **补齐 ~10 行“纯聚合全空”识别不会强制重查**：当 AI 写无 `GROUP BY` 的 `SELECT SUM(cost) FROM ads_daily WHERE channel = 'TokTik'` 时，MySQL 哪怕 0 行命中也会返回 **1 行 `[{"total_cost": None}]`**，Spec A 只判 `len(rows) == 0` 会漏掉它。补上识别后，工具仍返回 **`status="ok"` 且不扣重试次数**，只是顺手把现有的免费离线字典建议（如 `'TokTik' -> 'TikTok'`）与水位线提示附给 AI，由 AI 自主决定是否改写重查。

### Q26：PG 多轮记忆（`SessionStore`）的 3 张表分别干嘛的？视野白名单怎么轻量恢复、权限漂移怎么防越权？第 2 级 ~80% `Fast` 摘要压缩怎么切消息、提示词怎么写？

- **3 张 PG 表职责（迁移 `rev_0006`，SQLAlchemy 2.0 Core，每轮结束原子存盘 1 次）**：
  ```text
  agent_sessions (1条会话=1行, 供AI续聊)
    |-- actor / domain_code / status / version (乐观锁防双开标签覆盖)
    |-- access_scope_hash (权限指纹) / visible_table_refs (已看过表名清单)
    `-- working_messages + compression_summary (给AI看的压缩工作窗口)
          |
          +--> 1:N agent_turns (每轮1行只追加不改写, 供前端与复盘)
          |      `-- turn_index / user_question / assistant_answer /
          |          grounding_severity / produced_obj_ids / tool_trace / token_usage
          |
          `--> 1:N agent_data_objects (每个Parquet的身份证+血缘档案)
                 `-- (session_id, obj_id) / source_kind / sql / columns_meta /
                     row_count / is_truncated / lane / parquet_uri / parent_obj_ids /
                     referenced_tables / watermark_snapshot / access_scope_hash / expires_at
  ```
  - **为何拆出 `agent_turns`**：80% 摘要压缩只改写 `agent_sessions.working_messages`（给 AI 减负），**绝不覆盖 `agent_turns` 里的用户原话和 AI 完整回答**，保证 Spec C 网页翻历史聊天记录永远原貌呈现。
- **轻量恢复视野白名单 + 权限漂移防越权 + Spec A 多轮修复**：
  - PG 只存 `visible_table_refs`（已看过的表名列表），第 2 轮进入时按当前最新语义发布包与最新用户权限**实时重建 `GuardrailContext`**，自动感知漂移与权限收回；
  - 将 `AccessScope`（`project_ids`、`can_view_masked` 等）排序算 SHA-256 存为 `access_scope_hash`：第 2 轮权限变窄或变化时，**禁止复用旧 `obj_k.parquet`**，逼 AI 重查数仓套新 RLS；不同 `actor` 跨人访问 `session_id` 在 API 层直接拒绝；
  - `obj_id` 接续历史最大序号递增（杜绝第 2 轮撞名 `obj_1`）；0-Token 自纠成功后从 `working_messages` 摘掉失败初稿与纠错提示；第 2 轮不查新 SQL 直接解释历史表时，0-Token 数字池自动按需懒加载本会话仍有效的历史 `DataObject`（新查数回合零历史磁盘读取，仅纯追问或有未匹配数字时才读盘并懒格式化前 40 行供降级对照）。
- **第 2 级 ~80% `Fast` 摘要压缩怎么切分与兜底**：
  - 先跑第 1 级（~60% 零成本折叠旧工具输出），仍 ≥ 80% 有效窗口才触发第 2 级；
  - **切分边界**：死保 `[0]` 系统消息 + 代码从 PG 实时拼接的“活跃 `DataObject` 清单”，死保尾部**最近 2 个完整用户回合**（含当前轮，绝不拆散任何 `assistant(tool_calls)` 与 `role="tool"` 配对），只把中间已完结的老回合（连同上次旧摘要滚动合并）交给 `ModelRouter.complete("fast", temperature=0.0)`（**不写死小 `max_tokens`**，避免将来 `fast` 角色配成思考模型时被隐藏思考 token 截断）；若 `Fast` 模型超时/报错，打日志并安全跳过，绝不阻断主流程。
  - **压缩提示词 5 段结构化模板**：严禁编造/改写数字，固定输出 ① 用户核心目标与偏好、② 已确认业务口径与表/字段、③ 已产出数据对象引用（`obj_id`+原数字摘要）、④ 已验证结论与踩过的坑、⑤ 待续事项（≤ 800 字）。

### Q27：什么是 0-Token 降级（`hard_block` / `soft_warn`）？为什么 `grounding.py` 写 `data_objects[-1]` 只吐最后 1 张表是个 Bug，Spec B 怎么修？

- **什么是“降级”**：平时由 AI 写中文结论回答用户；一旦触发 **`hard_block`（如连续 2 次硬把 ROI 求和）或 12 步硬刹车**，[grounding.py](../src/datapilot/agent/grounding.py) 会直接扔掉 AI 写的文字，改由纯 Python 代码把数仓真查出来的表格拼成 Markdown 文本吐给用户（同理，`soft_warn` 会在保留 AI 正文的同时在文末附一张实查表方便对照）。
- **现存 Bug（看用户屏幕前后对比）**：目前代码写死了 `data_objects[-1]`（只取最后 1 张表）。假设用户问“查各国家花费明细，再给一个全公司总计”，AI 先查出 `obj_1`（10 行国家明细主表）再查出 `obj_2`（1 行总计 60,000）：
  - **修之前**：触发降级时，屏幕只吐最后那 1 行的 `obj_2`（`总花费 60,000`），把用户最想看的 10 行国家明细主表 `obj_1` 直接藏丢了！
  - **Spec B 修复方式（只展示本轮所有非空最终成果表）**：跳过 0 行空表，也跳过已经被本轮 DuckDB 当成原材料吃掉的半成品（即出现在本轮其他对象 `parent_obj_ids` 中的父对象）——
    - 上面独立查两表的例子里，`obj_1` 和 `obj_2` 都没被吃掉 → 屏幕把 `obj_1` 明细表和 `obj_2` 总计表**全部展示出来**；
    - DuckDB 拼表场景里，`obj_1`（投放中间表）和 `obj_2`（财务中间表）已合成最终成果 `obj_3` → 屏幕**只展示最终成品 `obj_3`**，不拿半成品刷屏。

### Q28：问数工作台一定要常驻双栏、每次查数都画图吗？为什么要加默认关闭的「生成可视化报告」显式开关？为什么本期暂缓 `skills/` 技能库？

- **绝不强行常驻双栏，也不必每次查数都画图**：
  - 闲聊（“你好”）、单值查数（“6 月项目 1 总花费是多少？”→ `$125,430.50`）或护栏拒答场景下，常驻半屏右栏只会出现难看的空白框或“一根孤零零的柱子”。改为 **按需展开画布**：无可视化报告时保持清爽居中单栏对话，仅在产出可视化报告块时滑出右侧画布，且交互表格是一等公民（不强行把明细清单画成丑图）。
- **显式「生成可视化报告」开关（默认关闭，`enable_visualization=False`）一石三鸟**：
  1. **快问快答零拖沓**：关闭时后端压根不挂载 `render_report_block`，AI 绝不会画蛇添足多绕一轮调画图工具；若查出数据，聊天气泡下方带折叠表、CSV 导出及「一键转可视化报告」按钮（点击直接复用当前会话已有 `obj_*` 零重查数仓出图）；
  2. **44 题评测 100% 零干扰**：评测默认 `enable_visualization=False`，工具清单与 Spec B 保持一致，避免新增画图工具导致步数超限或回归波动；
  3. **开启开关后有兜底**：开启开关但 AI 忘调画图工具或触发硬刹车降级时，自动把本轮末端非空数据对象包装成交互表格展到右侧，避免空画布；开启时 `render_report_block` 校验报错不扣 `max_sql_retries=3`，步数上限微调至 `14` 步防临门一脚被硬刹车。
- **为什么本期暂缓 `skills/` 技能库与 `load_skill`**：遵循 `AGENTS.md` “只写解决当前问题的最小代码、不为推测场景预留空壳”，当前尚无需要沉淀复杂图表/SOP 热更新的真实业务痛点，Spec C 先用 10 种内置标准 ECharts 图型 + 资格矩阵把主干跑透，连 `ChartSpec.template_id` 空壳也不预留，等真有模板复用需求时再向后兼容叠加。

### Q29：历史可视化报告如何“定格保留”？为什么不做“Parquet 过期后原地重查数仓”？历史报告放在哪里找？

- **为什么不做“过期后原地重查数仓刷回旧图”**（真实反例）：运营同学 **6 月 15 日** 查“6 月 8~14 日花费与 6 日 ROI”，当时 6 月 14 日队列尚未成熟，D6 ROI 显示 `12.5%`、左侧文字也写着 `12.5%`。若 **6 月 20 日** Parquet 过期后原地重跑 SQL 查数仓，6 月 14 日的 D6 ROI 已成熟变成 `44.68%`——**旧图突然变成新数，与当年文字结论自相矛盾**，且 DuckDB 多级血缘重跑极其脆弱。
- **极简定稿方案（全量定格可视化报告，普通对话保持轻量）**：
  - **未开可视化报告的普通文字对话**：不往 PG 存数据行，保持 Spec B 24 小时本地 Parquet；
  - **一旦开启可视化报告并产出了 `report_blocks`**：在 `agent_turns`（`rev_0007` 新增 `report_blocks` 与 `frozen_objects` JSONB）中按 `obj_id` 去重，把报告块绑定的全部数据对象（原始数值行 + `value_labels` + 列元信息 + 定格时间戳，沿用 Spec B 本身 10,000 行查询上限）**全量定格存 PG**。前端表格按 50 行/页分页浏览不卡浏览器，**任何历史可视化报告永久完整可看、可翻页、可 0ms 切图、可导 CSV**，彻底消灭“半截过期”复杂状态。
- **历史报告放哪里找**：工作台左侧边栏提供 **`[全部对话 | 历史报告]` 双 Tab 切换**；后端新增极薄接口 `GET /api/v1/agent/reports` 直接查 `agent_turns` 中 `report_blocks` 非空的轮次（零重复建表），点任意一条历史报告即载入原会话并定位右侧画布到该份定格报告，同一会话产出多份报告时也可点聊天气泡里的报告小卡片秒切。

### Q30：为什么 SSE 选“步骤/工具/图表块实时推 + 正文过 0-Token 核查后一次交付”而非逐字打字机？为什么跨端单位必须统一英文国际标准码并透传 Layer 1 物理列类型？

- **SSE 推送粒度取舍**：
  - 若开启大模型逐字打字机推送，AI 写正文时若误算不可加比率（如把两渠道 ROI 平均成 `50%`），2 秒后 0-Token 核查打回重写会导致**用户屏幕已读文字突然闪现假数再被整段擦除**；同时不同 OpenAI 兼容网关在 `stream=True` 分片拼接 `tool_calls` 与厂商扩展字段（如 Gemini `thought_signature`）上存在高兼容风险。
  - 改为**步骤 / 工具 / 报告块实时流式推送 + 最终正文过 0-Token 后一次性（`final`）交付**，用户既能实时看到检索、查数与右侧图表秒出，又 100% 杜绝假数闪现；意外刷新页面时后台继续跑完落 PG，前端同时提供显式「停止」按钮（底层 SSE vs WebSocket 原理见 [11-dev-engineering-qa.md](./11-dev-engineering-qa.md) Q31）。
- **为什么跨端单位必须统一英文国际标准码**：真实投放包曾混用中文 `美元`/`次`/`人` 与 `%`，而 `translator.py` 按英文 `usd`/`cny`/`ratio_0_1` 识别，若在代码里到处堆中文别名分支既丑陋又易漏。Spec C 统一采用**英文国际标准码**（ISO 4217 货币码 `USD`/`CNY` 等、`%`/`percent` 直接拼 `%`、`ratio_0_1` 先 ×100 再拼 `%`、`count` 千分位整数，其余自定义单位放表头/轴标题），并同步清洗 `investment_analysis.yaml`，前后端共享同一组格式化样例锁死一致。
- **为什么改动 Layer 1 透传物理 SQL 列类型**：`project_id = 1, 2, 3` 与 `slot = 2, 3` 在运行时都是整数，光靠运行时值类型在 0 行结果或衍生列时容易误判。通过 `ColumnAsset.data_type` 在数仓同步与 `publish()`（从 `warehouse_table_states.columns_snapshot` 补齐）透传物理 SQL 类型进不可变发布包与 `GuardrailContext`（旧快照向后兼容回退运行时类型），再结合语义线索确定性算出 `ColumnDisplayMeta.value_type` 与 `semantic_role`，让前后端 10 种常规图型 0ms 秒切与 5 条资格矩阵红线零猜测、零误差。

### Q31：为什么 Spec D 砍掉了业务事件日历、偏好记忆、点踩回流、独立审计表、自动分流器和 L3 自动评测，只保留 3 大核心？

- **防止单期摊子过大与提前造空壳**：早期路线图把 7 块弱耦合功能全塞进 Spec D，一并落地会横跨 6+ 后端包、多张新表与前后端治理页（3,000+ 行），违背最小代码与人类逐行审查铁律。
- **逐项看真实 ROI**：
  1. **业务事件日历（Events）**：高德实践明确警示——没有发版 Webhook 或广告变更日志等自动采集源时，全靠人工维护的日历两周后 100% 沦为僵尸空表；当前零自动事件源，真有重大变更/涨价事件，直接往现有语义层 `rules` 写一条带日期的业务规则就能零代码召回；
  2. **偏好记忆 / 点踩回流 / 独立审计表 / L3 自动评测**：均与“深度归因报告引擎”本身弱耦合，待系统真接入账号登录并放给业务同学试运行、攒出真实摩擦样本后再分别按需立项；
  3. **自动意图分流器（`IntentRouter`）**：前端直接做显式 `[极速问数 | 深度分析]` 切换，零分类延迟、零误判风险，44 题评测 100% 不受干扰。

### Q32：为什么删掉前端「生成可视化报告」勾选框，改由 AI 自主决定是否画图？怎么防极速模式把单值问答刷进「历史报告」、又不干扰 44 题评测？

- **产品心智更自然**：分析深度（极速 vs 深度）和要不要画图本不是互斥三选一，且普通业务同学每次提问前都要先判断“这题要不要勾画图”很累赘。改为输入框底部只留 `[极速问数 (默认) | 深度分析]` 二选一，两种模式均挂载 `render_report_block` 由 AI 自主判断——闲聊或单值查询（如“6 月项目 1 总花费是多少？”→ `$125,430`）不调画图，趋势/对比/深度分析才调画图滑出右栏并永久定格。
- **两项关键工程配套**：
  1. **极速模式取消“没调画图也强塞表格弹右栏”的强制兜底**：仅当 AI 主动调用 `render_report_block` 时才展开右侧画布并定格 PG（未调时聊天气泡仍保留折叠表 +「一键转可视化报告」按钮），彻底避免单值查数把「历史报告」列表刷成垃圾堆；仅**深度模式**因硬刹车没来得及出块时才兜底补交互表；
  2. **44 题评测零干扰**：后端保留 `enable_visualization` 参数（工作台默认 `True` 让 AI 自决，`evals/runner.py` 显式传 `False` 且 `mode="fast"`），保证 44 题基准分 100% 不受画图工具波动影响。

### Q33：独立裁判 `Self-Judge` 是“完全空白上下文”吗？没语义资产怎么判对错？为什么走 Function Calling 仍要留 1 次格式重试和降级？

- **不是“啥也不给的空白框”，而是“剥离主大脑废话推理链，只喂 4 样干净结构化证据卷宗”**：主大脑跑完 15 步后在原对话里自审极易受确认偏误影响“顺着前文圆谎”。`Self-Judge` 开全新干净上下文（不给主大脑中间试错独白，也不能再调工具查库），固定喂入 4 样硬证据：① 用户原题、基准日与 `ask_user` 补充确认；② 本轮从语义层真实召回的权威口径（公式/可加性/业务规则/表水位线）；③ 本轮实际执行的 SQL、绿黄标签、列元信息与前 40 行数据预览；④ 报告草稿正文与 `ChartSpec` 清单。从而精准揪出 0-Token 抓不到的 **SQL 漏过滤条件、实体张冠李戴、漏业务成熟期提醒、无证据硬下因果结论** 4 类错误。
- **Function Calling 主通道 + 1% 兜底**：给裁判挂唯一虚拟工具 `submit_judge_verdict(verdict, issues)` 并在 `llm/chat.py` 补可选 `tool_choice` 强制调用，比纯文本抠 JSON 稳得多。但在跨厂商 OpenAI 兼容网关下仍有约 1% 边缘坑（部分网关不支持 `strict: true` 导致枚举写歪/漏字段、或撞 `max_tokens` 把参数 JSON 截断、或忽略指定 `tool_choice` 直接回纯文本）。因此按“**底层网关 3 次网络退避重试 → Pydantic 校验失败再补 1 次格式重调 → 全部耗尽则 Fail-Open 保留已过 0-Token 的报告并在顶部明示审稿未完成**”三层守门。

### Q34：`Self-Judge` 揪出硬错后“返工 1 轮、最多 5 步”是靠提示词控制的吗？如果当前已经 24 步了会变成 29 步吗？为什么从 4 步放宽到 5 步？

- **不是靠提示词自觉，而是 Python 硬代码刹车强制拦截**（[runner.py](../src/datapilot/agent/runner.py)）：
  - 进入返工瞬间，代码硬锁定 `judge_revisions_used = 1`（绝不二次套娃）并改写循环步数天花板为 **`max_steps = counters.steps + 5`**；
  - **举例**：若主大脑初稿走了 `10` 步，返工时硬上限立即收紧到 `10 + 5 = 15` 步；若初稿刚好走到 `24` 步，也会额外给予 5 步返工配额（`24 + 5 = 29` 步），不会出现“只剩 1 步改不了”的尴尬；
  - 每步循环开头由 `check_hard_brakes()` 硬拦；任何返工中断路径（硬刹车 / 空文本 / 0-Token `hard_block`）统一走原子回滚，**同步还原返工前的正文、0-Token 核查状态与 `report_blocks` 报告块**（且不误触发深模式兜底明细表），并把横幅降为 `caveat_only`；若返工成功产出新数但模型忘记重新调用 `render_report_block`，系统自动清理返工前已过期的旧错图并基于新返工叶对象生成一致明细表，彻底杜绝“新文字配旧错图”或“旧文字配新图”。
  - 提示词里写「本轮返工最多 5 步」只是给模型的**倒计时节奏引导**，帮它收敛动作，而非把安全托付给提示词。
- **为什么不能只给 1 次调用，且最终从 4 步放宽到 5 步**：
  - **纯改文字/补口径说明**：1 步就能交卷；
  - **SQL 漏过滤条件（如忘加 `WHERE status='active'`）**：需要走完 `第 1 步重查 SQL -> 第 2 步 DuckDB 二次汇总（可选） -> 第 3 步批量替换图表 -> 第 4 步重写正文过 0-Token 交付`；若返工 SQL 不小心撞 1 次语法或护栏自愈，4 步刚好会在最后写正文前被硬刹车拉闸回滚，放宽到 **5 步** 即可留出 1 步自愈缓冲，正常 2~3 步修完的照样提前交卷、不花冤枉钱。

### Q35：思考模型（Thinking Models）的“隐藏思考 token”是什么？为什么 `Self-Judge` 曾触发容错降级？`budget.py` L2 摘要为何一并放开 `max_tokens`？

- **什么是隐藏思考 token**：新一代推理模型（如 `gemini-4-hydrogen`、OpenAI o3、DeepSeek-R1）在正式输出回复或工具调用前，会在后台先打一份不可见的“草稿纸”逐步核对逻辑。这份草稿纸虽然不出现在正文里，但**同样占用 `max_tokens` 输出配额**。
- **Spec D 实机踩坑复盘**：
  - 浏览器验收 11 块图表、23 张数据表的真实深度报告时，`Self-Judge` 首次触发容错降级（`未调用 submit_judge_verdict`）。
  - 用 3 行极短测试题实测 `gemini-4-hydrogen` 账单：`prompt_tokens=839`、`completion_tokens=73`，但 `total_tokens=1433`——**短短 3 行输入就消耗了 `521` 个隐藏思考 token**。放到 11 块大报告上，思考量轻易突破原本按老一代非思考模型习惯写死的 `max_tokens=1500`，模型在草稿纸阶段撞墙截断（`finish_reason="length"`），根本来不及输出工具调用。
- **根治措施（已落地并下沉回归测试）**：
  1. 移除 [judge.py](../src/datapilot/agent/judge.py) 与 [budget.py](../src/datapilot/agent/budget.py)（L2 滚动摘要）中人为写死的 `max_tokens=1500`，改为留空 `None` 沿用模型原生输出上限（与主循环保持一致）；
  2. 在 `judge.py` 显式识别 `finish_reason == "length"`，若将来真被截断会在横幅明确提示「裁判输出触达长度上限被截断，未完成工具调用」（详见 [11-dev-engineering-qa.md](./11-dev-engineering-qa.md) Q32）；
  3. 同步在 [test_self_judge.py](../tests/unit/test_self_judge.py) 与 [test_agent_core.py](../tests/unit/test_agent_core.py) 固化 `max_tokens is None` 断言，防止日后回退。

### Q36：裁判每次都是全新上下文且不查库，如何做 1 次格式重试？为什么仍要做卷宗定额封顶与三层优先排序？

- **不查库但用虚拟填表工具，重试“重交整表”而非“半截续写”**：
  - 裁判没有 `run_warehouse_sql` / `retrieve_context` 等业务工具，零副作用；只挂唯一虚拟工具 `submit_judge_verdict` 强制结构化交卷（与 `response_format: json_schema` 的底层对比见 [11-dev-engineering-qa.md](./11-dev-engineering-qa.md) Q32）。
  - 正常只调 1 次；若第 1 次没调工具、被截断或 Pydantic 校验失败（含 `verdict="revise"` 但 `issues=[]` 的矛盾结论），**绝不尝试拼接半截 JSON 续写**，而是在当前短对话追加纠错消息（没调工具补 `user` 提示；调了工具但字段错按 OpenAI 协议补对应 `tool_call_id` 的 `role="tool"` 校验错误回执）让模型重新提交完整结论表；第 2 次仍失败则立刻 Fail-Open 降级保留原报告。
- **全新上下文不做 L2 滚动摘要，但必须做“分区独立封顶 + 翻译态预览 + 三层优先排序”**：
  - **为什么必做分区封顶与合法 JSON 裁剪**：深度分析跑 20 步可能产出 20+ 张表，若不限体积既烧钱又可能爆窗；若整个卷宗 2 共用单一粗暴截串，几个巨长复合指标 `reference_sql` 就会把尾部的 `rules` 和 `tables`（水位线）全部切光。现行做法：卷宗 2 拆为 `rules(4k) / tables(3k) / metrics(5.5k) / value_anchors(1.5k)` 独立合法 JSON 预算且当前轮优先；卷宗 3 优先喂翻译与单位换算后的 **`display_rows`**（防码值误判为实体张冠李戴），按需补齐暂停前与 `parent_obj_ids` 历史父对象，并在 `18,000` 字符上限内按 `40 -> 20 -> 10 -> 5 -> 2 -> 0` 逐档收缩预览行数保证合法 JSON。
  - **三层对象优先排序**：在 [judge.py](../src/datapilot/agent/judge.py) 中固定按 **① 报告/图表直接引用的 `obj_id` 排最前 → ② 它们的上游父对象（`parent_obj_ids`，保证 DuckDB 成品表背后的原始数仓 SQL 不丢）排第二 → ③ 其余探索对象按最新倒序排**，彻底防止早期探索表挤掉最终成品表。

### Q37：裁判的审稿记录（`agent_turns.judge_review`）有必要落库存储吗？存什么、不存什么？

- **结论：只存几百字节的“最终审稿体检单 JSON”很有必要，但绝不存几万字的送审卷宗原文和思考草稿。**
  - 我们在现有 `agent_turns` 表上只加了 1 个可空 JSONB 列 `judge_review`（极速模式为 `NULL`，深度模式只存 `status / model / revised / revision_steps / summary / error_message / issues`，约 300~600 字节），不建新表，跟着每轮原本就要做的落库一起写入、零额外 DB 往返。
- **为什么要存（2 个刚需）**：
  1. **防“刷新就变脸”，保住历史报告的风险提示**：若深度报告生成时顶部挂着黄色提示「近 7 天 D29 归因未成熟，勿当真实崩盘」，不落库的话第二天从「历史报告」打开该黄色警告凭空消失，极易导致业务同学把未成熟数据当真下滑发出去；
  2. **线上可观测与后续演进（Evolution）数据源**：不用另建重型审计表，直接对 `agent_turns.judge_review` 查一条 SQL 就能统计线上深度分析的降级率（`status='degraded'`）、拦截返工率（`revised=true`）与高频错因分布（如哪类公式/过滤最常出错）。
- **唯一不需落库的例外**：只有当审稿完全作为隐形后台工序、前端压根不展示任何审稿状态/风险提示，且后期不关心降级率与命中统计时，才可省略落库。




