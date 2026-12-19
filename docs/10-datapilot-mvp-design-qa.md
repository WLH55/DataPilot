# DataPilot MVP 架构设计与开发问答手册（Q&A）

> **文档定位**：本文完整沉淀 DataPilot 在 Step 1（数据执行与护栏）、Step 2（PG 17 底座、语义层、大模型网关、血缘与偏好记忆）、Step 3（Agent 编排内核）与 Step 4（认证权限、FastAPI 接入与 Web 工作台）设计、评审与落地过程中产生的所有核心技术问答与大白话案例，便于后续回顾架构权衡与工程细节。  
> **关联权威文档**：[整体七层架构](./06-datapilot-architecture-design.md) ｜ [架构决策 ADR](./07-datapilot-architecture-decisions.md) ｜ [项目结构与选型](./08-datapilot-project-structure-and-tech-stack.md) ｜ [Cappy 调研](./01-cappy-deep-research.md) ｜ [NVIDIA Auto-Ontology 调研](./04-nvidia-auto-ontology-deep-research.md)

---

## 目录

- **一、项目推进策略与评测集核查**
  - [Q1：现有 64 道黄金评测集现在能直接跑吗？存在哪些问题？](#q1现有-64-道黄金评测集现在能直接跑吗存在哪些问题)
  - [Q2：为什么不一次性跑完所有 MVP，而是拆成 4 步渐进里程碑？](#q2为什么不一次性跑完所有-mvp而是拆成-4-步渐进里程碑)
- **二、数据执行、五层护栏与 0-Token 数字溯源（Step 1：`data/`）**
  - [Q3：SQL 护栏怎么设计？是五层护栏吗？端到端测试里怎么流转和表现？](#q3sql-护栏怎么设计是五层护栏吗端到端测试里怎么流转和表现)
  - [Q4：「0-Token 数字溯源」怎么做？会核对字段名和指标存在吗？跨度 90 天是写死的吗？](#q40-token-数字溯源怎么做会核对字段名和指标存在吗跨度-90-天是写死的吗)
  - [Q5：正文里的数字不是经过二次加工算出来的吗？怎么检查它确实来自 Parquet？](#q5正文里的数字不是经过二次加工算出来的吗怎么检查它确实来自-parquet)
- **三、底座模块、语义资产与混合检索（Step 2：`db/` + `semantic/` + `observability/`）**
  - [Q6：Step 2 做哪些模块、代码写在哪里？端到端测试里怎么流转？](#q6step-2-做哪些模块代码写在哪里端到端测试里怎么流转)
  - [Q7：什么是「DDL 轻量起草器」？它是干嘛的？](#q7什么是ddl-轻量起草器它是干嘛的)
  - [Q8：语义资产怎么存储？`semantic_embeddings` 长什么样？`value_anchors` 是干嘛的？](#q8语义资产怎么存储semantic_embeddings-长什么样value_anchors-是干嘛的)
  - [Q9：混合检索具体怎么做？没配向量模型质量差吗？不同资产能放进同一个 RRF 吗？](#q9混合检索具体怎么做没配向量模型质量差吗不同资产能放进同一个-rrf-吗)
  - [Q10：`check_answerable` 门卫具体怎么做，才能从自然语言提取可查资产？](#q10check_answerable-门卫具体怎么做才能从自然语言提取可查资产)
  - [Q11：可观测与合规审计表 `audit_traces` / `sql_audit_logs` 怎么做？存哪些字段？](#q11可观测与合规审计表-audit_traces--sql_audit_logs-怎么做存哪些字段)
- **四、可视化渲染、图表资格矩阵与双层 Skills（对标 Cappy）**
  - [Q12：Cappy 的自动报表图表是怎么画的？AI 自由发挥还是内置模板？](#q12cappy-的自动报表图表是怎么画的ai-自由发挥还是内置模板)
  - [Q13：前端内置 ECharts 到底画什么、怎么确定画什么？`eligible_chart_types` 是什么？](#q13前端内置-echarts-到底画什么怎么确定画什么eligible_chart_types-是什么)
  - [Q14：`skills/analysis/` 与 `skills/charts/` 怎么设计？要告诉 AI 12 种图吗？AI 怎么决定调不调 `load_skill`？](#q14skillsanalysis-与-skillscharts-怎么设计要告诉-ai-12-种图吗ai-怎么决定调不调-load_skill)
- **五、上下文工程与 60% 三级梯度减负（`llm/` + Step 3 `agent/`）**
  - [Q15：60% 折叠水位是什么意思？为什么不等 95% 再压？业界顶级项目怎么做？](#q1560-折叠水位是什么意思为什么不等-95-再压业界顶级项目怎么做)
  - [Q16：触发 60% 后具体怎么压缩？请给一个具象全过程例子](#q16触发-60-后具体怎么压缩请给一个具象全过程例子)
  - [Q17：企业指标公式、业务禁忌、偏好和存活表不是聊天中动态召回的吗？怎么做到既不全库注入、压缩时又死也不删？](#q17企业指标公式业务禁忌偏好和存活表不是聊天中动态召回的吗怎么做到既不全库注入压缩时又死也不删)
- **六、血缘记忆与显式偏好防篡改红线（Step 2：`memory/`）**
  - [Q18：局部 DAG 复用/失效规划怎么工作？为什么既要「24h TTL」又要「跨天标脏」？](#q18局部-dag-复用失效规划怎么工作为什么既要24h-ttl又要跨天标脏)
  - [Q19：显式偏好是全量召回吗？生命周期、优先级金字塔以及「硬拦截企图覆盖企业指标或 RLS」到底在什么场景触发？](#q19显式偏好是全量召回吗生命周期优先级金字塔以及硬拦截企图覆盖企业指标或-rls到底在什么场景触发)
  - [Q20：偏好表与语义表分开存储，门禁在代码里怎么发现越界？换无害 Key 或差一个字母怎么办？（已定案）](#q20偏好表与语义表分开存储门禁在代码里怎么发现越界换无害-key-或差一个字母怎么办已定案)
- **七、认证权限、历史报告快照、Web 工作台与网络安全（Step 4：`api/` + `web/`）**
  - [Q21：Step 4 的登录注册、权限体系（RBAC + 行级 RLS）和 Web 工作台交互是怎么定稿的？](#q21step-4-的登录注册权限体系rbac--行级-rls和-web-工作台交互是怎么定稿的)
  - [Q22：点历史报告时「原始 Parquet 过了 24 小时，自动无缝切到保存的快照并显示温和提示」是什么意思？](#q22点历史报告时原始-parquet-过了-24-小时自动无缝切到保存的快照并显示温和提示是什么意思)
  - [Q23：接口请求时怎么携带鉴权？是 Token 还是 Cookie Session？为什么最终不留 `Authorization: Bearer`？](#q23接口请求时怎么携带鉴权是-token-还是-cookie-session为什么最终不留-authorization-bearer)
  - [Q24：什么是「Next.js 同源转发」？配了 Nginx 后还需要 Next.js 转发吗？](#q24什么是nextjs-同源转发配了-nginx-后还需要-nextjs-转发吗)
  - [Q25：什么是「防 CSRF 配套」？为什么说 `Bearer` 不会中 CSRF，钓鱼网站不能先偷 Token 再调接口吗？](#q25什么是防-csrf-配套为什么说-bearer-不会中-csrf钓鱼网站不能先偷-token-再调接口吗)

---

## 一、项目推进策略与评测集核查

### Q1：现有 64 道黄金评测集现在能直接跑吗？存在哪些问题？

**结论**：在核心业务层完成前还跑不了端到端评测（目前只有 JSONL 题库，尚无 `pytest -m eval` Runner），且核查后发现现有题库存在 **5 个需后续校准的问题**，因此决策**先用测试数仓搭通核心系统，再回头治理评测集**：

1. **题干剧透过多**：部分题目直接把物理表名、字段名、完整公式甚至防扇出提示写进提问里，测不出语义层找表与口径消歧的真实水平。
2. **快照存在空列/脏数据且与测试数仓脱节**：部分历史快照中存在指标列全 0（如 D1~D6 全 0 导致算漏也能满分）、留存率倒挂、同字段量纲差 100 倍（`0.3` vs `33.0`）等问题，且快照校验脚本未真跑 `duckdb_sql`。
3. **L3 图表期望未对齐 `core` 契约**：[`contracts.py`](../src/datapilot/core/contracts.py) 定义了 12 种标准 `ChartType` 枚举，而部分 L3 题目写了 `bar_line`、`grouped_bar`、`pie_for_roi` 等非枚举字符串。
4. **权限上下文尚未与 `UserContext` 精确映射**：部分题目只声明了角色与 `allowed_project_ids`，但 IAA 系表按 `report_id` 隔离，需明确角色到表/列白名单与 RLS 过滤的映射。
5. **快照残留少量开发库痕迹**：包含 dev 环境命名与内部路径，后续对外或做纯净回归集前需做脱敏清理。

---

### Q2：为什么不一次性跑完所有 MVP，而是拆成 4 步渐进里程碑？

把 6 大核心层一次塞进单个 PR 会导致审查失控、难以逐层吃透原理。按依赖顺序拆为 **4 步渐进里程碑**，每一步都有独立 OpenSpec 提案、离线单测、真实容器集成测试和独立只读审计：

| 阶段 | OpenSpec 变更名 | 核心范围 | 状态 |
| :--- | :--- | :--- | :--- |
| **Step 1** | `data-execution-and-guardrails` | `src/datapilot/data/`：5 层 SQL AST 护栏 + Doris/MySQL 只读适配器 + Zstd Parquet + 瞬时 `:memory:` DuckDB + 0-Token 数字溯源 | 已完成并提交 |
| **Step 2** | `db-semantic-and-llm-foundation` | `deploy/` PG 17 + `db/` + `observability/` + `llm/` + `semantic/` + `skills/` + `memory/` | 已完成并提交 |
| **Step 3** | `agent-core-orchestrator` | `src/datapilot/agent/`：LangGraph 内核 + PG 断点续传 + 60% 三级上下文减负 + 5 类硬刹车 + 7 个原子工具 + Fast/Deep 策略 + HITL 大纲确认 + 独立 `Self-Judge` | 已完成并提交 |
| **Step 4** | `api-and-web-workbench` | `src/datapilot/api/`（FastAPI REST/SSE + 认证审批 + RBAC/RLS）+ `web/`（Next.js + ECharts 自适应分屏报告工作台 + 0ms 切图 + 历史报告快照 + 管理员页） | 设计定稿，待提议开发 |

---

## 二、数据执行、五层护栏与 0-Token 数字溯源（Step 1：`data/`）

### Q3：SQL 护栏怎么设计？是五层护栏吗？端到端测试里怎么流转和表现？

**结论**：准确说是 **「5 道前置放行闸 + 1 道出库后置门禁」**。核心原则是 **90% 通用规则在离线 `sqlglot` 语法树（AST）中统一拦截，10% 引擎方言成本检查下沉到各自适配器（`data/adapters/`），绝不在护栏里写 `if engine == "doris"`**。

```mermaid
flowchart TD
    IN["AI / 调用方传入原始 SQL + UserContext"] --> G1["第 1 关：语法与只读闸（AST 通用）"]
    G1 --> G2["第 2 关：视野 + 列/PII 封锁 + 子查询包裹 RLS（AST 通用）"]
    G2 --> G3["第 3 关：顶层 AND 裸列分区裁剪闸（AST 通用）"]
    G3 --> G4["第 4 关：三态可加性 + 主键感知双事实表防扇出闸（AST 通用）"]
    G4 --> G5["第 5 关：引擎原生 EXPLAIN 物理成本预检（Doris / MySQL 各自实现）"]
    G5 --> EXEC["只读会话执行（超时 + 内存限额 + 行数上限）"]
    EXEC --> POST["后置门禁：全量落不可变 Parquet + 40 行双份预览 + 反 SELECT NULL + 0 行探针 + 0-Token 数字溯源"]
```

#### 1. 五道前置闸 + 后置门禁分工

- **第 1 关（语法与只读闸）**：仅允许单条 `SELECT / WITH / UNION`；多语句分号、写操作（`UPDATE/DELETE/DROP/ALTER`）、危险函数（`SLEEP`、`LOAD_FILE`、`read_parquet` 等）直接**红牌熔断（`FailClosedError`）**；拼写/括号错误给**黄牌打回（`RecoverableToolError`）**。
- **第 2 关（视野 + 列/PII 侧信道封锁 + 子查询包裹 RLS）**：
  - 未检索过的新表给黄牌（`Not-in-View`）；未授权表或黑名单联邦库（如 `mysql_catalog.*`）直接红牌。
  - 扫描 `SELECT / WHERE / GROUP BY / HAVING / ORDER BY / JOIN ON` 全子句，碰禁查列或 PII 列即红牌；物理表 `SELECT *` 给黄牌。
  - **子查询包裹式 RLS（给表套安全壳）**：不是在 `WHERE` 后面简单拼 `AND`（会被 `OR`/CTE/`UNION ALL`/`LEFT JOIN` 穿透），而是把物理表整体替换为：
    `(SELECT 允许且非PII的列 FROM 原表 WHERE 行权限条件) AS 原别名`
- **第 3 关（顶层裸列分区裁剪闸）**：带分区日期列的大表必须在顶层 `WHERE ... AND ...` 中用裸列限定范围，支持字符串日期与整数日期（如 `20260721`）；套函数（如 `DATE_FORMAT(stat_date, ...)`）或塞进 `OR` 分支一律黄牌打回。
- **第 4 关（三态可加性 + 双事实表防扇出闸）**：禁止对 `non_additive` 比率列写 `AVG(ctr)`；禁止对 `semi_additive` 快照人数跨多天直接 `SUM`；同层 `SELECT` 直接 JOIN 两张事实表时核对复合主键，只有 1:1 完全对齐才放行，否则黄牌要求先分 CTE 预聚合/去重。
- **第 5 关（物理成本预检）**：Doris 跑 `EXPLAIN` 检分区命中数并一票否决无等值 `NESTED LOOP JOIN`；MySQL 跑 `EXPLAIN FORMAT=JSON` 拦截大表全表扫描（`access_type = "ALL"` 且估算行数超阈值，小维度表放行不误杀）。
- **出库后置门禁**：全量落不可变 Zstd Parquet；模型只看前 40 行/单格 ≤ 200 字符；拦截伪造 `SELECT NULL`；0 行结果自动拆最多 3 条 `LIMIT 1` 探针定位错条件；最终文案必过 0-Token 数字溯源。

#### 2. 端到端测试里的 3 种典型表现

1. **绿灯改写放行（`OR` 穿透 RLS 试探）**：运营仅被授权 `project_id IN (9)`，提交 `WHERE (project_id = 5 OR project_id = 9)`。第 2 关把物理表包成 `(SELECT ... FROM table WHERE project_id IN (9)) AS table`，即使外层写了 `OR`，结果 Parquet 里**只有项目 9 的数据，项目 5 一分钱不泄露**。
2. **黄牌打回重写（双事实表扇出 + `AVG(ctr)`）**：7 维广告表直接 `LEFT JOIN` 5 维 GA4 表且求 `AVG(ctr)`。卡死在第 4 关抛 `RecoverableToolError`，**0 次连库**，并返回改写指引让 Agent 改成 CTE 去重桥接 + 分子分母分别求和。
3. **红牌立即熔断（侧信道偷看禁查列）**：`designer` 角色无权查 `cost_micros`，SQL 没在 `SELECT` 中输出，却偷偷写 `ORDER BY SUM(cost_micros) DESC`。第 2 关全子句扫描直接抓获并抛 `FailClosedError("COLUMN_ACCESS_DENIED")`，**0 重试、不连库、立刻诚实拒答**。

---

### Q4：「0-Token 数字溯源」怎么做？会核对字段名和指标存在吗？跨度 90 天是写死的吗？

#### 1. 「0-Token 数字溯源」具体怎么做？

不调用大模型（0 费用、约 10 毫秒），用纯 Python 确定性代码（[`post_gates.py`](../src/datapilot/data/post_gates.py)）分 4 步核对正文数字与 Parquet 结果表：

1. **抽取正文数字**：正则提取千分位、小数、正负号、百分比 `%`、货币符号和常见中文量级（如 `1.2万`）。
2. **剔除非业务数字（防误伤）**：自动忽略日期（`2026-12-18`）、版本号（`v3.5.1`）、显式编号（`项目 5`、`project_id = 5`）、排名/天窗词（`Top 5`、`D7`、`7日留存`）与列表序号。
3. **构建合法数字白名单池**：读取本轮所有存活 Parquet 数值列，收录 4 类值：
   - 原始单元格数字；
   - 百分比/单位等价换算（`×100` / `÷100` 加舍入容差）；
   - 单列汇总（`SUM` / `AVG`）；
   - 单步两行对比（绝对差值 `A - B`、变化率 `(A - B) / B × 100%`、列占比 `x / SUM × 100%`）。
4. **对账与兜底**：全部命中则放行；发现任意未命中数字（如 `ungrounded_numbers = [3.45]`），退给 Agent 重写 1 次；重写仍不通过则**确定性降级**，弃用 AI 文案改由 Python 模板直接吐出原表数据摘要。

> **能力边界**：0-Token 溯源能 100% 封死“无中生有编造数字”，但抓不出把两个真实数字写反的“张冠李戴”；这类语义对应问题在 Deep 模式下由独立上下文的 `Self-Judge` 复核。

#### 2. 它会核对字段名、指标存不存在吗？

**不会把这些塞给数字溯源，因为前面关卡已各司其职提前卡死：**

| 核对内容 | 负责关卡 | 说明 |
| :--- | :--- | :--- |
| 表/字段是否存在、有无权限 | 语义层 `check_answerable` + 第 2 关 AST 护栏 | 幻觉字段在第 2 关直接截杀，根本不会发往数仓 |
| 指标公式、必带过滤、可加性 | 语义层 `routes[]` + 第 4 关 AST 护栏 | 错用 `AVG(ctr)` 或漏必带条件在第 4 关黄牌打回 |
| 画图字段是否在结果表中 | `core.validate_chart_eligibility` | 缺列直接报 `MISSING_CHART_COLUMN` |
| 正文数字是不是瞎编的 | 后置 0-Token 数字溯源 | 专注核对正文数字与 Parquet 真实值一致 |

#### 3. 跨度「90 天」是写死的吗？

**不是写死的。** `90` 天只是 `TableGuardrailSpec.max_partition_span_days` 的默认值，完全按表在语义层独立配置：
- 小时级超大表可配 `14` 天；
- 日级趋势汇总表可配 `180` 或 `365` 天；
- 配置成 `None` 表示“必须带裸列分区条件，但不限制最大天数”；
- 不分区的小维度/配置表设 `partition_column=None`，不强制要求日期条件。

---

### Q5：正文里的数字不是经过二次加工算出来的吗？怎么检查它确实来自 Parquet？

**核心架构原则**：**严肃的二次加工不靠 AI 脑袋心算，而是让 AI 调 `run_duckdb_sql` 算完自动落成新 Parquet（如 `obj_2.parquet`）**；核查时会把本轮所有 Parquet（`[obj_1, obj_2, ...]`）一起建白名单池，算好的数原本就在单元格里。只有极简顺口心算（总和、差值、占比、涨跌幅、小数转百分比）由白名单池自动推导覆盖。

#### 具象对账例子

假设查数仓落盘 `obj_1.parquet`：

| `country_code` | `country_name` | `cost` (元) | `roi` (小数) |
| :--- | :--- | ---: | ---: |
| `ID` | Indonesia | `6217.44` | `0.1365` |
| `MX` | Mexico | `819.31` | `0.0816` |
| `MY` | Malaysia | `651.85` | `0.0574` |

AI 准备返回正文：
> “上周项目 5 消耗 Top 3 国家合计消耗 **7,688.60** 元。其中印尼（ID）消耗 **6,217.44** 元，占 Top 3 消耗的 **80.87%**，转化 ROI 为 **13.65%**；墨西哥（MX）消耗 **819.31** 元，比马来西亚（MY，**651.85** 元）高出 **167.46** 元（高出 **25.69%**）；整体平均点击率约为 **3.45%**。”

`verify_answer_numbers(正文, [obj_1.parquet])` 逐项对账结果：

| 正文片段 | 识别类型 | 查白名单池（含舍入容差） | 判定 |
| :--- | :--- | :--- | :---: |
| `项目 5`、`Top 3` | 编号 / 排名词 | 自动忽略 | 跳过 |
| `7,688.60` | 业务数字 | 命中 `SUM(obj_1.cost)` | ✅ 通过 |
| `6,217.44` / `819.31` / `651.85` | 业务数字 | 命中原始单元格 | ✅ 通过 |
| `80.87%` | 业务数字 | 命中占比 `6217.44 / 7688.60 × 100` | ✅ 通过 |
| `13.65%` | 业务数字 | 命中等价百分数 `0.1365 × 100` | ✅ 通过 |
| `167.46` / `25.69%` | 业务数字 | 命中两行差值与变化率 | ✅ 通过 |
| **`3.45%`** | **业务数字** | **池子完全找不到（压根没查点击率）** | ❌ **抓获幻觉** |

如果 AI 偷懒心算多步复杂公式（如“剔除异常值后的加权扣税 ROI”），算出来的数字进不了白名单池会被直接打回——从而**倒逼 AI 用 DuckDB 算完落 `obj_2.parquet`**，既防大模型算术出错，又能让前端精准溯源。

---

## 三、底座模块、语义资产与混合检索（Step 2：`db/` + `semantic/` + `observability/`）

### Q6：Step 2 做哪些模块、代码写在哪里？端到端测试里怎么流转？

Step 1 完成了“安全取数和算数的手脚（`data/`）”，Step 2 补齐了“记事本 + 业务词典 + 模型接线 + 血缘与技能手册”：

| 模块 | 代码目录 | 核心职责 |
| :--- | :--- | :--- |
| **1. 系统单库底座与审计** | [`deploy/docker-compose.yml`](../deploy/docker-compose.yml)、[`src/datapilot/db/`](../src/datapilot/db/__init__.py)、[`src/datapilot/observability/`](../src/datapilot/observability/__init__.py) | 单机 PG 17（`pgvector` + `pg_trgm`）、SQLAlchemy 2.0 Core + `psycopg3` + Alembic 15 张表、数据源密码加密落库、标准 OTel 埋点与 PG 审计表 |
| **2. 四角色模型网关与预算** | [`src/datapilot/llm/`](../src/datapilot/llm/__init__.py) | 单默认配置兜底 + 4 角色按需覆盖（`Embed` 严格显式开启）、`tenacity` 瞬时故障重试、`tiktoken` 真 Token 计算与 60% 折叠水位 |
| **3. 通用语义层与双层 Skills** | [`src/datapilot/semantic/`](../src/datapilot/semantic/__init__.py)、[`skills/charts/`](../skills/charts/)、[`skills/analysis/`](../skills/analysis/) | 通用 Doris/MySQL DDL 轻量起草器、PG 存储与 YAML/JSON 导入、分桶同 ID RRF 混合检索、`check_answerable` 门卫、双层纯数据 `SkillRegistry` |
| **4. 血缘记忆与显式偏好** | [`src/datapilot/memory/`](../src/datapilot/memory/__init__.py) | `DataObject` 局部 DAG 复用/失效（24h TTL + 跨天标脏）、显式 `propose -> confirm -> supersede` 偏好、90 天休眠、红线命名空间拦截 |

> **为什么 `SkillRegistry` 放在 `semantic/` 而不是 `agent/` 下？**  
> 因为仓库架构红线规定 `agent/` 禁止直接 `import` 数据库层（`db/`），而 Skill 支持 PG 热更新覆盖；放在 `semantic/` 后，Step 3 的 `agent/` 只需调用 `semantic/` 即可天然遵守依赖方向铁律。

```mermaid
flowchart LR
    subgraph S1["第一幕：冷启动建档（跑一次）"]
        W1["真 Doris(4表) + MySQL(26表)"] --> D["DDL 轻量起草器<br/>SHOW CREATE TABLE + 熔断抽样"]
        D --> PG1[("真 PG 17<br/>30 张表草稿 + value_anchors")]
    end

    subgraph S2["第二幕：一次问数全链路流转（Step 2 + Step 1）"]
        Q["用户提问 + 角色权限"] --> CA["1. check_answerable<br/>无匹配直接 0 SQL 拒答"]
        CA --> RET["2. PG 混合检索<br/>分桶 RRF + 转 TableGuardrailSpec"]
        RET --> SK["3. 加载生效偏好 & Skill<br/>+ tiktoken 算预算"]
        SK --> EX["4. Step 1 DataExecutor<br/>五层护栏 -> 真查数仓 -> Parquet/DuckDB"]
        EX --> LIN["5. 写血缘(obj_1/obj_2->obj_3)<br/>+ 局部重算校验 + 0-Token 溯源"]
        LIN --> AUD["6. OTel + PG 审计表落账"]
    end

    PG1 -.-> CA
    PG1 -.-> RET
```

---

### Q7：什么是「DDL 轻量起草器」？它是干嘛的？

一句话大白话：**它是一个“自动扫表建档员”**（实现在 [`src/datapilot/semantic/drafter.py`](../src/datapilot/semantic/drafter.py)）。

如果数仓有几十张表、几百个字段，全靠人工手工录入表名、列名、主键和日期列极度耗时。起草器会自动完成 4 件事：
1. 用只读账号调用严格校验过的 `SHOW CREATE TABLE`（不破坏 `execute_query` 纯 `SELECT/WITH` 铁律）和列元数据接口；
2. 自动解析表/列注释、数据类型、复合主键（包括 Doris `UNIQUE/AGGREGATE/DUPLICATE KEY` 与 MySQL `PRIMARY KEY`）以及分区日期列（并对整数日期列做 100% 样本格式校验防误判）；
3. 保守标记疑似敏感 PII 列，并对非敏感、非高基数 ID 维度列做**带行上限和超时熔断的小抽样**，把高频枚举值写入 `value_anchors`；
4. 在 PG 中生成 `status = "draft"` 的表底稿——**绝不替人瞎编任何业务指标公式，且再次扫描绝不覆盖人工已审核盖章的 `certified` 资产**（结构不兼容时只做漂移告警）。

---

### Q8：语义资产怎么存储？`semantic_embeddings` 长什么样？`value_anchors` 是干嘛的？

#### 1. PG 17 中的 6 组语义表结构（[`tables.py`](../src/datapilot/db/tables.py)）

| PG 表名 | 存什么 | 一行记录示例 |
| :--- | :--- | :--- |
| `semantic_tables` + `semantic_columns` | 物理表与物理字段 | 表 `dws_ads_daily`（主键、分区列 `dt`、最大跨度 90 天）；列 `cost_usd`（`additive`）、`phone`（`is_pii=true`） |
| `semantic_terms` | 业务实体与黑话同义词 | `name="广告系列"`，`synonyms=["计划", "买量计划", "campaign"]`，绑定表 `dws_ads_daily` |
| `semantic_metrics` | 认证业务指标与多路径 `routes[]` | `name="roas"`，`synonyms=["买量回本"]`，公式 `SUM(rev)/SUM(cost)`，`non_additive`，`routes=[先查DWS日表, 再查DWD明细]` |
| `semantic_rules` + `semantic_events` | 业务排坑规则与事件日历 | 规则：“D7 归因需 7 天成熟期”；事件：“2026-12-05 iOS 订阅调价” |
| `value_anchors` | 列里具体高频枚举取值 | `(dws_ads_daily, campaign_name, 'UAC_US_Holiday_V2')`、`(country, 'US')` |
| `semantic_embeddings` | 隔离向量索引表（配 `Embed` 才写） | 按 `collection` 区分 `table / column / term / metric / fewshot` |

#### 2. `semantic_embeddings` 表具体长什么样？

用 `collection` 把 5 类资产逻辑隔离，防止搜指标时被 500 个物理字段挤出 Top-K；同时用不写死维度的 `HALFVEC()` + `dimensions` 列兼容不同向量模型（如 1536 维 OpenAI / 1024 维 `bge-m3` / 2048 维 NVIDIA），换模型无需改表结构：

| `id` | `collection` | `asset_id` | `content_text`（拿去算向量的文本） | `dimensions` | `embedding` (`halfvec`) |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `emb_1` | `table` | `tbl_01` | `dws_ads_daily \| 每日广告投放汇总表 \| 别名: 投放日报` | `1536` | `[0.012, -0.045, ...]` |
| `emb_2` | `column` | `col_03` | `dws_ads_daily.cost_usd \| 广告花费美元 \| 消耗, 买量支出` | `1536` | `[0.031, 0.088, ...]` |
| `emb_3` | `metric` | `met_01` | `roas \| 广告投资回报率 \| 别名: 买量回本 \| 收入除以花费` | `1536` | `[-0.022, 0.064, ...]` |
| `emb_4` | `term` | `trm_01` | `广告系列 \| 别名: 计划, campaign \| Google 广告计划` | `1536` | `[0.009, -0.017, ...]` |

#### 3. `value_anchors` 表到底是干嘛的？

**一句话**：建表语句（DDL）里只有“列名”，没有“格子里具体存的什么值”；`value_anchors` 就是常见业务取值的**反查通讯录**。

- **没有它怎么翻车**：用户问 *“帮我查 `UAC_US_Holiday_V2` 在美区上周花了多少钱？”* 表名和列名里根本没有 `UAC_US_Holiday_V2` 这串活动名，且表里国家存的是 `'US'` 不是 `'USA'`，AI 一写 `WHERE country = 'USA'` 就查出 0 行。
- **有了它之后**：一查 `value_anchors` 立刻定位到 `dws_ads_daily.campaign_name = 'UAC_US_Holiday_V2'` 与 `country = 'US'`，既找对表又写对过滤值。

---

### Q9：混合检索具体怎么做？没配向量模型质量差吗？不同资产能放进同一个 RRF 吗？

#### 1. 先纠正一个关键算法问题：异构资产绝不能混进同一个 RRF！

RRF（倒数排名融合 $\sum \frac{1}{k + \text{rank}}$）**只对同一类 ID 集合的多路排名列表有效**——把 `metric_id`、`table_id` 和 `value_anchor` 丢进同一个 RRF 锅里算，ID 根本对不上。

正式实现（[`src/datapilot/semantic/retriever.py`](../src/datapilot/semantic/retriever.py)）严格采用 **「分桶同 ID 做 RRF + `value_anchors` 投影投票与独立值槽位 + 确定性顺藤摸瓜补全」**：

1. **指标桶（只排 `metric_id`，Top 5）**：向量（`collection='metric'`） + 词面（`pg_trgm` 扫名称/同义词/描述） → 同 ID 做 RRF。
2. **术语桶（只排 `term_id`，Top 5）** & **范例 SQL 桶（只排 `fewshot_id`，Top 3）**：同理各自桶内同 ID 做 RRF。
3. **物理表桶（统一投影到 `table_id`，Top 6）**：
   - 路 A（向量）：搜 `collection IN ('table', 'column')` → 命中的列归属到所属 `table_id`；
   - 路 B（词面）：`pg_trgm` 搜表/列名称、描述与同义词 → 归属到所属 `table_id`；
   - 路 C（`value_anchors` 一鱼两吃）：① 命中的锚点将其 `table_id` 投影进表桶参与高权重 RRF 投票；② 锚点自身 `(table, column, value)` **单独放入返回包的 `value_anchors` 槽位**告诉 AI 精确 `WHERE` 条件。
4. **确定性顺藤摸瓜补全**：命中指标自动补齐 `routes[]` 绑定表；再按最终表集合精准 SQL 拉出关联的 `semantic_rules` 和日期重叠的 `semantic_events`，并翻译成 Step 1 护栏吃的 `TableGuardrailSpec`。

#### 2. 没配向量模型时质量是不是很差？怎么兜底？

**实话实说：是的。** `pg_trgm` 本质是字符滑窗字面匹配，如果用户用完全不重合的大白话（如问“买量回本率”，库里只有英文 `roas` 且没配同义词），纯 `pg_trgm` 确实抓不到。因此：
- **生产环境强烈建议配一个便宜快速的 `Embed` 模型**（如 `text-embedding-3-small`、`text-embedding-v3` 或本地 `bge-m3`），让三路全开；
- **无 Embed 冷启动兜底**：未配置 `Embed` 且库里活跃表总数 `≤ 50` 张时，检索结果顺带附上一份极短的 **`catalog_directory`（表名 + 一句话简介目录）**，让大模型看一眼目录就能点名选表，不至于变瞎。

---

### Q10：`check_answerable` 门卫具体怎么做，才能从自然语言提取可查资产？

借鉴 NVIDIA Auto-Ontology 的 `entity_coverage` 思路，核心是 **“先拆必选要素清单 → 逐项点名核销 → 算覆盖率三档决策”**：

1. **拆必选要素清单**：由轻量 LLM（或可注入抽取器）剥掉语气词、时间词和画图指令，只抽必须由数仓提供的业务实体/指标/具体过滤值：
   - 例 A：*“上周美区 Google 投放 ROAS 怎么跌了？”* → `["美区", "Google 投放", "ROAS"]`
   - 例 B：*“去年双十一线下门店的租金是多少？”* → `["线下门店", "租金"]`
   - 例 C（半可答）：*“这款 App 上月美区收入和抖音投流花费各是多少？”* → `["App", "美区", "收入", "抖音投流花费"]`
2. **逐项点名核销**：对清单中每个词 `e`，只核验活跃状态（`certified`/`draft`，排除 `incompatible`/`deprecated`）的资产，满足其一即算已覆盖：
   - ① 命中 `semantic_tables / columns / terms / metrics`（向量或 `pg_trgm` 过阈值）；
   - ② **靠 `value_anchors` 救援命中**（如具体活动名或国家码 `'US'` 属于格子里的值，靠锚点救回）。
3. **计算覆盖率 `coverage = 已覆盖数 / 清单总数`**：
   - `1.0`（例 A）：放行查数；
   - `0.0`（例 B）：0 次查数仓直接诚实拒答；
   - `0 < coverage < 1.0`（例 C）：返回缺失清单，告知“收入可查但库里无抖音投流花费”，绝不拿其他费用字段乱凑。
   - **Fail-Closed 铁律**：拆词模型报错/超时直接抛错，**绝不偷偷返回 `1.0` 蒙混放行**。

---

### Q11：可观测与合规审计表 `audit_traces` / `sql_audit_logs` 怎么做？存哪些字段？

#### 1. 为什么拆成 1 对多两张表 + 如何自动落账？

1 次用户提问（1 个 `trace_id`）可能发 0 次 SQL（门卫拒答），也可能发 3~5 次 SQL（试错改写 + 多表查询），因此拆为父子两表：
- **`observability/tracing.py`**（[`tracing.py`](../src/datapilot/observability/tracing.py)）基于标准 OpenTelemetry (`opentelemetry-api/sdk`) 挂载极薄的 `PostgresSpanExporter`，配合 `structlog` 自动透传 `trace_id` 落库；未来若需接入 Langfuse / Jaeger 只需加一个 OTLP Exporter，业务代码零改动。

#### 2. 两张表核心字段一览

| 表名 | 分组 | 核心字段 | 作用 |
| :--- | :--- | :--- | :--- |
| **`audit_traces`**<br>（1 次提问 = 1 行主账） | 身份与模式 | `trace_id`(PK), `session_id`, `user_id`, `role`, `department_id`, `policy_mode` | 定位调用人、会话与快/深模式 |
| | 门卫与状态 | `question_text`, `answerable_score`, `status`(`ok`/`refused`/`error`/`interrupted`), `error_code` | 追踪拒答率、异常与中断 |
| | 召回与成本 | `retrieved_assets`(JSONB), `llm_tokens_in`, `llm_tokens_out`, `model_roles_used`, `latency_ms`, `retrieval_ms`, `warehouse_ms`, `span_summary`, `created_at` | 复盘召回上下文、Token 成本与耗时瓶颈 |
| **`sql_audit_logs`**<br>（每次过护栏/查库 = 1 行，含被拦记录） | 关联与引擎 | `id`(PK), `trace_id`(索引), `step_index`, `user_id`, `role`, `datasource_id`, `engine` | 归属哪次请求第几步、打向哪个引擎 |
| | 改写前后 SQL | `raw_sql`, `rewritten_sql` | 原始 SQL vs 套完 RLS 子查询后的实际执行 SQL |
| | 权限与裁决 | `tables_accessed`(JSONB), `rls_applied`, `rls_policy_hash`, `decision`(`allowed`/`blocked_fail_closed`/`blocked_recoverable`/`timeout`/`error`), `block_gate`, `block_code` | 合规审计“谁查了什么、RLS 是否生效、哪关拦了什么错” |
| | 产出与耗时 | `row_count`, `obj_id`, `exec_ms`, `created_at` | 关联落盘 Parquet 与执行耗时 |

---

## 四、可视化渲染、图表资格矩阵与双层 Skills（对标 Cappy）

### Q12：Cappy 的自动报表图表是怎么画的？AI 自由发挥还是内置模板？

结合对 `cappy-26.4.0` 源码与官方文档的调研，结论非常清晰：**既不是让 AI 手写 ECharts/HTML 代码，也不是死板套一整张大模板——而是「前端内置标准 ECharts 组件 + 提示词选图规则 + AI 自主组合并绑定 `query_id`」**：

1. **前端内置固定组件（React + Apache ECharts）**：提供 `<chart query="..." type="line|bar|pie|..." />`、`<table />`、KPI 卡片与正文数字引用标签，AI 绝不手写 ECharts JS 代码。
2. **日常分析靠 Prompt 选图规则，固定周报靠 `playbooks/*.md`**：没指定剧本时，AI 按 `<ChartAndMapRulesBlock>` 的基本规则自己挑 2~4 张图并绑定 `query_id`；指定剧本时则稳定按剧本出固定章节与图表。
3. **对 DataPilot 的落地对齐**：日常简单问数**不需要先调 `load_skill` 才能画图**，AI 直接输出纯数据 `ChartSpec` 即可；`skills/analysis/` 对应 Cappy 的 `playbooks/`，`skills/charts/` 只是可选的高阶复合图表配方；此外我们比 Cappy 多了 `eligible_chart_types` 数学防呆矩阵与 0ms 合法切图。

---

### Q13：前端内置 ECharts 到底画什么、怎么确定画什么？`eligible_chart_types` 是什么？

#### 1. 前端怎么确定画什么？

假设 AI 查出 `obj_1`（列：`dt` 时间、`cost_usd` 可加花费、`roas` 不可加回报率）：
- **AI 只输出纯 JSON `ChartSpec`（零 JS / 零 HTML）**：
  ```json
  {
    "chart_type": "dual_axis",
    "obj_id": "obj_1",
    "title": "近7天投放花费与 ROAS 趋势",
    "encodings": { "x": "dt", "y": ["cost_usd"], "y2": ["roas"] }
  }
  ```
- **前端内置安全渲染器把 JSON 翻译成真图**：前端（Step 4）预置 12 种 `ChartType`（`line`、`bar`、`stacked_bar`、`stacked_area`、`pie`、`dual_axis`、`funnel`、`waterfall`、`heatmap`、`scatter`、`table`、`kpi_card`）的固定翻译函数，拿浏览器已拉到的 `obj_1` 全量行直接生成 ECharts `option` 渲染，彻底防 XSS 且永无语法报错。

#### 2. `eligible_chart_types`（图表资格矩阵）是什么？

写在 [`contracts.py`](../src/datapilot/core/contracts.py) 里的确定性数学防呆规则，干两件事：**① 拦住 AI 选错图；② 控制网页右上角“一键切图”哪些按钮能点、哪些灰掉。**

- **例子 A（各国家花费：`cost_usd` 为 `additive` 可加）**：花费求和与占比有数学意义 → 合法集合为 `[line, bar, pie, waterfall, funnel, table]` → 网页上点“饼图” **0 毫秒本地瞬间切换**，不需重问 AI。
- **例子 B（各国家 ROAS：`roas` 为 `non_additive` 不可加）**：美国 ROAS `1.8` + 英国 ROAS `1.5` = `3.3` 毫无数学意义 → 合法集合仅为 `[line, bar, table]` → 网页上**饼图/堆叠图/瀑布图按钮自动灰掉**；若 AI 错选 `pie`，后端 `validate_chart_eligibility` 当场拦截退回重写。

---

### Q14：`skills/analysis/` 与 `skills/charts/` 怎么设计？要告诉 AI 12 种图吗？AI 怎么决定调不调 `load_skill`？

#### 1. 双层纯数据 Skills 设计（[`skills.py`](../src/datapilot/semantic/skills.py) + [`skills/`](../skills/)）

- **优先级热更新**：`user > department > enterprise > builtin`（仓库出厂内置为纯 Markdown + 纯 JSON，PG 后台可免发版覆盖；Pydantic 硬校验拦截任何 `<script>`、JS 函数、`python` 可执行代码块等恶意内容）。
- **两类分工**：
  - `skills/analysis/*.md`（如 [`anomaly_attribution_sop.md`](../skills/analysis/anomaly_attribution_sop.md)）：对标 Cappy `playbooks/`，沉淀通用分析步骤（定大盘 → 拆结构/Mix-Shift → 核事件日历与证据分级 → 给可选项），不写死任何物理表名。
  - `skills/charts/*.md` + `*.json`（如 [`dual_axis_spend_rate.json`](../skills/charts/dual_axis_spend_rate.json)）：可选的高阶图表配方（说明适用数据列形态 + 左柱右折线/色板/均值线等纯 JSON 样式）。

#### 2. 要不要在提示词里告诉 AI 有这 12 种图？

**要，靠“三层配合”而不是手写几百行死提示词：**
1. **工具 Schema 自动注入**：`render_report_block` 工具的 `chart_type` 参数直接由 `ChartType` 枚举生成 JSON Schema，AI 天然只看到这 12 种合法值。
2. **System Prompt 仅补 3~4 行极简选图习惯**：时间趋势用 `line`/`dual_axis`、分类排行用 `bar`、单值用 `kpi_card`、可加占比用 `pie`、明细用 `table`。
3. **后端 `validate_chart_eligibility` 硬兜底**：选错立即退回合法列表让 AI 改选。

#### 3. AI 怎么决定调不调用 `load_skill`？（模式决定 vs AI 自己决定）

**两层配合：外层由模式决定“发不发钥匙”，内层由 AI 看极短目录自己决定“用不用、用哪本”：**

| 场景 | 决策机制 | 运行表现 |
| :--- | :--- | :--- |
| **日常快问（`FastPolicy`）** | 模式直接关掉复杂分析 SOP | 防 AI 加戏拖慢速度；查完 `obj_1` 直接吐 `ChartSpec(chart_type="line", template_id=None)`，前端默认样式秒画 |
| **深度报告（`DeepPolicy`）** | 模式注入 1 行/条的轻量技能目录 → AI 自己挑 | 问“为什么跌了”时 AI 自己调 `load_skill("anomaly_attribution_sop")` 并按需调 `dual_axis_spend_rate`；无对口 SOP 时就不调 |
| **用户手工指定模板** | 用户/系统确定性指定 | 直接注入对应 `skill_key` 按模板执行 |

---

## 五、上下文工程与 60% 三级梯度减负（`llm/` + Step 3 `agent/`）

### Q15：60% 折叠水位是什么意思？为什么不等 95% 再压？业界顶级项目怎么做？

在 [`src/datapilot/llm/tokens.py`](../src/datapilot/llm/tokens.py) 中，`check_context_budget()` 每次调用大模型前用真实 `tiktoken` 计算两个桶：
- **`protected_tokens`（受保护核心桶）**：永远不许裁剪；
- **`history_tokens`（可压缩历史桶）**：对话记录、旧工具返回、试错 SQL。

当 `(protected_tokens + history_tokens) / max_context_tokens >= 0.60` 时，`should_fold` 置 `True`，提醒 Agent 压缩历史。

**为什么 60% 就亮黄灯，不等到 95%？**
1. **防 Context Rot（上下文腐烂）**：窗口塞满旧报错和长表格后，模型注意力会迅速稀释、忘记开头口径红线，且延迟与成本大增。
2. **留足后续工具与长报告缓冲**：深度分析后面还要查数和吐长报告，95% 才压极易直接超窗报 HTTP 400。
3. **用真 `tiktoken` 防中文低估**：`字符长度 / 4` 对中文常低估 2~3 倍，真实 BPE 计数避免误判爆窗。

**业界顶级项目横向对比**：

| 项目 | 核心上下文工程策略 | 对 DataPilot 的启发 |
| :--- | :--- | :--- |
| **Claude Code** | 大幅提前自动压缩水位（如 1M 模型默认 400K 触发），先清旧工具输出再摘要历史，压缩后重读核心规则文件 | 印证“提前水位（60%）+ 受保护核心桶永不裁”是主流最佳实践 |
| **Manus** | **可逆外置**（长内容落文件系统只留路径指针）+ **死保 KV-Cache 前缀命中**（静态前缀置顶且不中途乱改声明） | Parquet + `obj_id` 即为可逆外置；Step 3 `PromptComposer` 吸收稳定静态前缀原则 |
| **Cappy 26.4.0** | 工具双份输出（40 行给模型 / 全量给 UI）+ `explore` 只读子体隔离探索上下文 | 已吸收双份输出，Step 3 落地独立子体，并用真 `tiktoken` 补齐中文估算缺陷 |

---

### Q16：触发 60% 后具体怎么压缩？请给一个具象全过程例子

把模型上下文想象成一张 **10 万格子的工作台**（6 万格 = 60% 警戒线），以 **“运营追查近 14 天美国区 Google 广告 ROAS 下跌 20%”** 为例，三层梯度减负逐级触发：

#### 第一层：平时就在防膨胀（状态外置，0 Token）
第 3 步 `run_warehouse_sql` 查出 **5,000 行明细**（若全塞进对话约占 180,000 Token，直接爆窗）。系统把 5,000 行全量写入硬盘 `obj_1.parquet`，对话里只给 AI 看 **前 40 行样例 + 列名/行数摘要**，并受 `single_tool_char_limit = 8000` 字符硬帽保护（约 2,500 Token）。后续用 `run_duckdb_sql` 照样查全量，精度零损失。

#### 第二层：刚过 60% 先做「旧工具输出折叠 / Observation Masking」（0 Token、几乎零损失）
聊到第 9 步总占用达到 **63,000 Token（63%）**：受保护区占 12,000，第 1~6 步旧检索长表结构/旧 SOP/旧报错/3 份前 40 行样例共占 34,000，最近 3 轮（第 7~9 步）占 17,000。

系统用纯代码字符串替换（0 费用、<1ms）：**护身符区 + 最近 3 轮一字不动**，把 3 轮以前的旧工具大段返回折叠成一行备忘锚点：
```text
【折叠前（第 3 步报错，3,000 Token）】GuardrailError: MISSING_PARTITION_FILTER ... [一长串报错与原 SQL]
【折叠后（30 Token）】              [已折叠：第 3 步 SQL 因缺 dt 分区被拦，已在第 4 步修正]

【折叠前（第 4 步样本，4,000 Token）】2026-12-05 | Camp_US_01 | ...（整整 40 行）
【折叠后（55 Token）】              [已折叠：第 4 步产出 obj_1（5,000 行，列：dt, campaign_id, spend_usd, revenue_usd），原表在本地 Parquet，可随时用 run_duckdb_sql 复查]
```
> **瘦身效果**：第 1~6 步从 34,000 → ~600 Token，总占用从 **63,000 掉回 ~29,600（29.6%）**。

#### 第三层：折叠完还超 60%，才调 `Fast` 模型做「滚动摘要」
若不断追问（加拆 iOS/Android、同比去年、横向对比英国/巴西、汇总周报）聊到第 22 轮，即便旧工具全折成锚点，光来回纯文字讨论又涨到 **62,000 Token**。此时才调便宜快速的 `Fast` 模型，把最老的第 1~15 轮按硬模板压成约 **1,500 Token** 的结构化备忘录（强制保留：**① 用户已确认口径与约束、② 所有存活 `obj_id` 及列名、③ 已验证关键结论、④ 当前待办**），而 **受保护区 + 最近 2~3 轮原文（第 20~22 轮）纹丝不动**，总占用降回 **~28,500（28.5%）**。

> **为什么平时不动、到 60% 才批量清一次桌？**  
> 为了吃满云端 **KV Cache（前缀缓存）**——平时只在末尾追加，前半段一字未改，缓存持续命中（大幅降费提速）；只有顶到 60% 时才一次性批量清桌打回 ~30%，之后又能连续命中多轮缓存。

---

### Q17：企业指标公式、业务禁忌、偏好和存活表不是聊天中动态召回的吗？怎么做到既不全库注入、压缩时又死也不删？

**绝不把全公司几百个指标和规则一次性塞进 Prompt！** 上下文实际上分三块，进来的时机和压缩策略各不相同：

| 区块 | 什么时候进来？ | 装什么（例子） | 满 60% 压缩时动不动？ |
| :--- | :--- | :--- | :---: |
| **① 固定底座（永久静态）** | 第 1 轮就钉死在最前面 | AI 身份纪律、7 个工具定义、Fast/Deep 基础规则 | **绝对不动**（吃满前缀缓存） |
| **② 本次命中的“护身符板”（动态按需）** | **按当前问题动态召回的极小集合**（如 2 个命中指标、2 条命中规则、当前用户 3 条生效偏好、本会话存活 `obj_id` 目录，共仅 1~3K Token） | 第 1 轮问美国区 ROAS，只挂 ROAS 公式 + 3 天归因延迟规则 + 美元偏好 + `obj_1`/`obj_2` 列摘要；中途改问“会员续费率”再增量挂新命中的口径（去重有上限） | **压缩时死也不删** |
| **③ 对话与工具流水区** | 每聊一轮往末尾追加 | 完整聊天、40 行表格样例、`retrieve_context` 原始 14K 表结构长清单、旧报错栈 | **唯一动刀减肥区域** |

- **为什么既不破坏缓存、又不会在压缩后失忆？**
  - 平时未达 60% 时：① 钉死在最前，② 动态召回结果与 ③ 工具记录顺着对话往末尾追加，前缀缓存一直命中；
  - 触及 60% 清桌那一刻：系统把 ③ 里冗长的原始表结构预览和旧报错折叠/摘要，但把 ② 里已经激活的少数核心规则、认证公式、用户偏好和存活 `obj_id` 摘要原样保留在受保护区——避免聊到第 15 轮时 AI 忘记第 1 轮查出的“近 3 天归因延迟”红线而算错账。

---

## 六、血缘记忆与显式偏好防篡改红线（Step 2：`memory/`）

### Q18：局部 DAG 复用/失效规划怎么工作？为什么既要「24h TTL」又要「跨天标脏」？

实现在 [`src/datapilot/memory/lineage.py`](../src/datapilot/memory/lineage.py)。

#### 1. 局部 DAG 复用/失效（改一半条件只重算一半）

假设第 1 轮产出 4 份 Parquet，形成依赖图（DAG）：
```text
obj_1 (Doris 广告花费表)  ──┐
                            ├──► obj_3 (DuckDB 拼表算 ROAS) ──► obj_4 (分渠道拆解)
obj_2 (MySQL 订阅收入表)  ──┘
```
第 2 轮用户追问：*“把订阅收入剔除试用期订单（`is_trial = 0`）重算 ROAS！”*  
调用 `plan_invalidation(records, changed_obj_ids=["obj_2"])`，从 `obj_2` 顺着下游广度遍历（自带防环检查），精准输出：
- **`reusable_ids = ("obj_1",)`**：广告花费不受影响，**直接复用现成 `obj_1.parquet`，省掉一半数仓扫描**；
- **`stale_ids = ("obj_2", "obj_3", "obj_4")`**：分别标记失效原因 `modified`、`upstream_stale:obj_2`、`upstream_stale:obj_3`，仅重算受影响分支。

#### 2. 为什么既要有「24h TTL」又要有「跨天标脏」？

- **24h TTL**：每份 Parquet 创建时设定 `expires_at = created_at + 24h`，过期标 `expired`（`ttl_expired`），支持定时清理防磁盘撑爆。
- **跨天标脏（`mark_cross_day_stale=True`）**：防 **“没满 24 小时但跨零点了”** 的暗坑。例如昨晚 **23:30** 查了“近 7 天花费” `obj_1`，今天凌晨 **01:30**（仅过 2 小时）追问——虽然没到 24h TTL，但日历已跨天、数仓 T+1 已跑出新一天数据，“近 7 天”日期窗变了；代码检测到 `created_at.date() < now.date()` 自动将 `obj_1` 及所有下游标脏（`cross_day`），强制重查最新数据。

---

### Q19：显式偏好是全量召回吗？生命周期、优先级金字塔以及「硬拦截企图覆盖企业指标或 RLS」到底在什么场景触发？

实现在 [`src/datapilot/memory/preferences.py`](../src/datapilot/memory/preferences.py)。

#### 1. 不是全库全量、也不是向量检索，而是「作用域精确 SQL 拉取」

`load_active_preferences(user_id, department_id)` 只用确定性 SQL 拉取 `status = 'active'` 且属于**当前用户或当前部门**的偏好（默认上限 20 条）：
- 个人+部门经确认的偏好通常就 3~15 条，不占上下文；
- **绝不用向量检索拉偏好**：用户问“上周营收怎么样？”时根本不会提“币种”二字，向量搜反而会把“默认展示 USD”漏掉。

#### 2. 生命周期与 90 天自动休眠

- **`propose`（草稿 `proposed`）**：用户说习惯按周看，AI 不能偷偷生效，只能先提议草稿由前端弹窗让用户点确认（防随口一句临时条件变成“幽灵永久记忆”）。
- **`confirm`（确认 `active`）**：用户确认后生效，可随时在前端查看或关闭。
- **`supersede`（原子顶替 `superseded`）**：日后确认同键新值（如币种由 `USD` 改为 `CNY`），同一 PG 事务内先加行锁把旧记录置 `superseded`（记录 `superseded_by`），再激活新记录，配合唯一索引保证永不出现两条打架的生效偏好。
- **90 天自动休眠（`dormant`）**：每次加载刷新 `last_used_at`；连续 90 天未用自动休眠移出上下文，避免陈年旧习惯悄悄干扰今天分析。

#### 3. 「硬拦截企图覆盖企业指标或 RLS」到底在干嘛？3 个真实场景一看就懂

**大白话**：个人习惯只能管“展示风格、默认粒度/币种”等无伤大雅的事，**绝不能借“记住我的偏好”去私改公司统一指标公式或绕过权限**。`validate_preference_key` 就是写入记忆前的保安：

1. **场景 1（正常习惯 → 放行）**：运营小李说“以后金额默认看美元” → 键 `display.currency = "USD"` → 放行，确认后生效。
2. **场景 2（企图私改公司口径 → 当场拦死）**：小李说“记住我的偏好：以后算 ROAS 别扣退款！” → AI 试图写 `metric.roas` → 命中受保护命名空间 `metric`，当场抛 `FailClosedError` 拒绝入库（防止小李以后算出的 ROAS 与财务/老板全对不上；AI 只能回复：本次可单独算一列临时参考值并注明差异，改公司口径请走治理审批）。
3. **场景 3（企图借偏好绕过权限或花式绕过校验 → 一律拦死）**：试图写 `rls.country = "ALL"`（偷看无权大区）、`pii.phone = "unmask"`（屏蔽脱敏），甚至故意加前导点、改大写、加空格或换下划线绕过（如 `.metric.roas`、`Metric.ROAS`、`rls_policy_override`、`pii-unmask`）→ 代码会**先全小写归一、禁止前导符号与空格、按 `.` `:` `/` 切段并同时拦下 `ns_` / `ns-` 前缀变体**，只要沾上 14 个受保护命名空间（`metric` / `certified_metric` / `rls` / `security` / `permission` / `acl` / `pii` / `guardrail` / `rbac` 等）连数据库门都进不去。

#### 4. 五层优先级金字塔（冲突时怎么裁决）

```text
  第 1 层（最高）：安全 / 权限红线（RLS 行级权限、敏感列禁查）   ← 铁律，谁说话都不好使
        ▲
  第 2 层：企业认证指标（语义层统一定义的 ROAS、净收入公式）      ← 偏好不能覆盖
        ▲
  第 3 层：本次用户指令（current_instruction，今天这一句临时要求）← 临时覆盖个人/部门习惯
        ▲
  第 4 层：个人确认偏好（user，平时确认过的个人习惯）             ← 覆盖部门默认
        ▲
  第 5 层（最低）：部门默认偏好（department，如投放部默认人民币）
```

**日常冲突示例（第 3 / 4 / 5 层配合）**：投放部默认金额用**人民币**（第 5 层）→ 小李个人确认了用**美元**（第 4 层压过第 5 层，平时出美元）→ 今天给国内老板汇报，小李临时说“**今天按人民币出**”（第 3 层压过第 4 层，本次出人民币，且**不会改坏**他平时存的美元偏好）。而第 1、2 层由代码硬锁死，任何下层偏好或对话指令都无法越权覆盖。

---

### Q20：偏好表与语义表分开存储，门禁在代码里怎么发现越界？换无害 Key 或差一个字母怎么办？（已定案）

#### 1. 当前代码的真实边界（坦白说清，不夸大）

`user_preferences`（偏好表）和 `semantic_metrics`（语义指标表）确实是两张分开的表。在 Step 2 当前落地的 [`preferences.py`](../src/datapilot/memory/preferences.py) 里，`validate_preference_key` **并未跨表查询 `semantic_metrics`，也未扫描 `preference_value` 中的自由文本**——它目前只在结构键名（`preference_key`）层面做 **14 个敏感命名空间的黑名单拦截**。

因此，单靠当前黑名单存在两个可绕过点：
1. **换无害 `key` 夹带私货**：如 `key = "display.note"`、`value = "以后算 ROAS 别扣退款"`，黑名单会放行；
2. **改一个字母避开重名**：如 `key = "custom.roas_v2"`，黑名单也会放行。

#### 2. 真绕过去会发生什么？分两种情况

- **企图绕过安全权限（RLS / PII 敏感列）→ 依然 100% 穿不透**：哪怕恶意文本混进偏好并进入 Prompt，最终发往数仓的 SQL 仍要过 **Step 1 五层 SQL AST 硬护栏**（强制子查询套壳 RLS + 禁查列红牌熔断），偏好表无法突破物理安全底线。
- **企图篡改企业认证指标口径（如“算 ROAS 不扣退款”）→ 存在真实风险**：因为使用的是合法表和合法列，SQL 护栏不会拦，若自由文本进了 Prompt 确实可能误导 AI 算错口径。

#### 3. 个人私下造一个“差一个字母的新指标名”（如 `roas_v2`）行不行？

从企业治理原则看**不建议写入个人偏好表**：
- 临时看一次 → 在当前对话里直接要求“多算一列未扣退款参考值”（本次有效，不入永久偏好）；
- 长期要用 → 去语义治理后台正式建一个公开透明的新指标（如 `gross_roas`），避免每人私存一套口径导致开会拉数全对不上。

#### 4. 彻底堵死缝隙的三道防线 & 待拍板设计方案（留待 Step 3 前/中敲定）

为了从根上堵住“换无害 Key / 自由文本夹带公式”的漏洞，规划用三道防线收口：
1. **偏好类别白名单（Allowlist）**：仅放行 4 类安全前缀（`display.*` / `report.*` / `filter.*` / `format.*`），且值限定为短标量/枚举，不开放可写长篇业务公式的自由文本备注槽位；
2. **Step 3 `propose_memory` 工具层跨表核对**：编排层同时持有 `semantic_store` 与 `preference_manager`（保持 `memory/` 与 `semantic/` 零耦合），写入偏好前自动对照 `semantic_metrics` 的已认证指标名与同义词，撞库即拒收；
3. **Step 3 `PromptComposer` 作用域隔离**：将偏好包裹在独立作用域标签中，声明仅用于展示格式与默认筛选，严禁覆盖企业认证指标公式。

> **待拍板的设计落点（两种方案权衡）**：
> - **方案 A（底层收紧）**：直接把 4 类安全前缀白名单和短值校验补进 [`src/datapilot/memory/preferences.py`](../src/datapilot/memory/preferences.py)，连同单测一起收口，从存储层彻底杜绝非白名单键写入；
> - **方案 B（分层解耦，Step 3 落地）**：保持 `memory/` 作为通用偏好存储组件（保留当前敏感命名空间黑名单兜底），把 **4 类业务白名单 Schema + `semantic_metrics` 跨表核对 + Prompt 隔离**统一放在 Step 3 的 `agent/` `propose_memory` 工具层实现。
> **最终落地定案（Step 3 已完成）**：采用 **方案 B**——保持 `memory/preferences.py` 通用底层解耦，在 Step 3 [`src/datapilot/agent/tools.py`](../src/datapilot/agent/tools.py) 的 `propose_memory` 工具中完整落了 4 类安全前缀白名单、短值/禁多句 prose 校验、NFKC + 零宽字符清理后的已认证 `semantic_metrics` 跨表撞库核对，以及 `PromptComposer` 作用域隔离。

---

## 七、认证权限、历史报告快照、Web 工作台与网络安全（Step 4：`api/` + `web/`）

### Q21：Step 4 的登录注册、权限体系（RBAC + 行级 RLS）和 Web 工作台交互是怎么定稿的？

通过 7 轮 `/grill-me` 逐项决策，Step 4（`api-and-web-workbench`）锁定以下核心设计：

| 决策项 | 最终定稿方案 | 核心理由与红线 |
| :--- | :--- | :--- |
| **1. 登录与注册** | 开放账号密码自助注册，新账号默认 `pending_approval`（待审批、零表权限）；`dev`/`test` 环境可初始化演示账号，生产环境关闭 | 兼顾自助申请便利与数仓核心数据安全；密码用 Python 原生 `hashlib.scrypt` + 随机盐存储；未审批账号访问查数接口一律 `Fail-Closed` 拦截；底层预留 `AuthProvider` 接口便于后续零改造接入飞书/钉钉/OIDC SSO |
| **2. 权限模型（RBAC + RLS）** | **角色管表/列/PII/功能权限 + 用户级数据范围管行级 RLS**，并配极简 Web 审批与权限页 | 避免按国家/业务线裂出几十个细碎角色（如统一用 `投放运营` 角色，审批小李时只需配 `country = US`）；若表要求行级过滤而用户既无「全区」又无范围值，**直接从 `UserContext` 剔除该表（Fail-Closed）**；依赖 PG 不透明 Session 每次请求实时查库，改权或禁用秒级生效 |
| **3. 视觉风格** | **极简专业浅色数据工作台**（参考 Linear / Stripe / Hex：冷白 `#F8FAFC` + 卡片白 `#FFFFFF` + 极细边框 + 克制深青蓝主色 `#0F766E` + 等宽数字 `tabular-nums` + 出版级低饱和图表色板） | 彻底告别“黑底霓虹 AI 玩具感”，第一眼建立严谨可信的分析工具心智，截图可直接贴进周报 PPT；底层全量 CSS Token 化为日后暗色模式留口 |
| **4. 工作台布局** | **自适应分屏工作台**：可折叠左侧栏（历史对话 / 我的报告）+ 对话区（空态居中优雅开场）+ 出图/报告时丝滑展开的右侧可拖拽交互画布（支持一键全屏） | 既不让空态右侧大块留白，又不把宽图表和 10+ 列数据表挤死在窄聊天气泡里 |
| **5. 左右分工、溯源与导出** | **右侧做「完整交互报告画布」**（含琥珀色 `Self-Judge` 风险横幅 + 可点击数字溯源高亮正文 + 12 类纯数据防 XSS ECharts + 0ms 合法切图条 + 禁用图原因悬浮提示 + 可排序搜索明细表 + 一键导出 PNG/CSV/Markdown），左侧保持利落（精简问答 + 折叠式 SQL 透明胶囊 + Deep 大纲/追问/偏好审批卡） | 不在左右重复贴两遍长文；业务同学看清爽结论、点数字溯源即可验真，分析师点开 SQL 胶囊即可核对原始 SQL vs RLS 改写后 SQL；且每轮报告自动落库 PG 永久回看 |
| **6. 管理员后台范围** | 仅 `admin` 可见，包含「待审批与用户权限/RLS 调整 + 角色表列策略查看」+「只读审计与资产状态页签（SQL 审计日志、Token 统计、数据源与语义表清单）」 | 满足审批闭环与上线排错验真，同时把复杂的语义在线编辑、Skill 上传与 Evolution 留到 MVP 之后，控制变更体积 |
| **7. 前端技术栈** | **`Next.js` (App Router) + `React` + `TypeScript` + `Tailwind CSS` + `Apache ECharts` + `pnpm`** | 与 [08-datapilot-project-structure-and-tech-stack.md](./08-datapilot-project-structure-and-tech-stack.md) 完全一致，支持同源流式转发与完整类型安全 |

---

### Q22：点历史报告时「原始 Parquet 过了 24 小时，自动无缝切到保存的快照并显示温和提示」是什么意思？

**大白话结论**：你周一让 AI 做出来的图文分析报告，哪怕放到周五再点开给老板看，**图表照样完好无损、照样能 0ms 把折线图切柱状图、照样能看明细和导出，绝不会变成一片空白或报错“文件已过期”**。

#### 用一个具体时间线讲透

1. **周一上午 10:00（生成报告）**：
   - 你问“上周美区 Google 投放 ROAS 为什么跌了？出份分析报告”。
   - AI 查出的全量结果落成服务器硬盘上的临时数据文件 `obj_1.parquet`（相当于**“服务器临时草稿箱里的超大原始 Excel”**）。为了不撑爆硬盘、也防止拿旧草稿误当最新数继续二次计算，这套临时文件定有 **24 小时自动过期清理（24h TTL）** 的规矩。
2. **如果没有「历史快照」会怎样？**
   - 周五下午开周会时，你从左侧「我的报告」点开周一那份报告——网页去硬盘找周一的 `obj_1.parquet`，发现过了 24 小时已经被清掉了，整份报告里的图表全部报错碎掉。
3. **有了「历史快照」以后怎么运作？**
   - 周一生成报告的那一刻，后端除了把报告文字、SQL 证据链、图表配置存入 PG `chat_turns`，还会顺手把**画这些图真正用到的数据行**（例如按天/按渠道汇总出的几十行，上限保护 2,000 行，体积很小）作为**轻量保鲜快照**一并存进 PG。
   - **24 小时内（比如周一下午）打开**：硬盘原 Parquet 还在，直接读原文件（哪怕 10,000 行全明细都能翻，也能继续追问让 DuckDB 复用算）。
   - **超过 24 小时（比如周五）打开**：后端发现硬盘原文件已过期，**自动悄悄改读 PG 里随报告存的快照数据**来渲染画布——你看到的图完全正常，鼠标悬停、0ms 切图、看明细、查 SQL、导 PNG/CSV/Markdown 全都照常工作；只是画布右上角多一行温和提示 **`历史快照 · 生成于 12-15`**，提醒大家这是当时拍下的定格数据，而非刚刚重查的最新数。
   - **诚实边界**：若某次原始查询有 10,000 行超大明细，快照为保护 PG 体积只留前 2,000 行（画图与常规预览绰绰有余）；24 小时后若要翻第 2,001 行以后，界面会明确提示“原文件已过 24 小时保留期，如需全量明细请重新运行查询”。

---

### Q23：接口请求时怎么携带鉴权？是 Token 还是 Cookie Session？为什么最终不留 `Authorization: Bearer`？

**结论**：Step 4 统一收口为 **「`HttpOnly Cookie` 装 PG 不透明 Session Token（随机长串，不用 JWT）」**，不再额外留多余的 `Authorization: Bearer` 分支。

#### 1. 先破除误解：`Bearer` ≠ JWT
- `Authorization: Bearer <内容>` 只是“装凭证的信封格式”；信封里既可以装 JWT，也可以装我们 PG 里那个纯随机 Session 串。
- 我们**全栈不用自包含 JWT**，因为 JWT 在过期前无法及时撤销——管理员一旦禁用账号或收紧行级 RLS，旧 JWT 仍能继续查数，对企业数仓风险太高。

#### 2. 完整请求链路
1. **登录成功（`POST /api/v1/auth/login`）**：后端生成 32 字节加密随机串（不透明 Session Token），**只把 SHA-256 哈希存进 PG `user_sessions` 表**，并通过响应头下发安全 Cookie（响应体不吐明文 Token）：
   ```http
   Set-Cookie: dp_session=<随机串>; HttpOnly; SameSite=Lax; Path=/
   ```
   （生产 HTTPS 自动附加 `Secure`）。
2. **后续所有接口与 SSE 流式请求**：浏览器在同源地址下**自动携带 `Cookie: dp_session=...`**，前端 JS 读不到也偷不走。
3. **后端验权**：取 Cookie 算一次 SHA-256 查 PG `user_sessions`（确认未过期、未注销），再实时关联 `users + roles + user_rls_scopes` 拼出最新 `UserContext`——改权/禁用下一毫秒即生效。
4. **退出登录**：PG 中将该条 session 标为 `revoked_at = now()` 并清除浏览器 Cookie。

#### 3. 为什么 Step 4 干脆砍掉 `Authorization: Bearer` 兼容分支？
- Step 4 的主入口就是 Web 浏览器，且自动化测试（`httpx`）与 `curl` 原生支持 Cookie；
- 砍掉后登录接口绝不返回明文 Token，彻底杜绝前端误存 `localStorage` 的隐患，也符合仓库“只写当前必需最小代码”原则；
- 未来建设只读 MCP Server 或外部程序接入时，再单独设计专门的「个人 API Key / OAuth 令牌」，把“人用浏览器登录”和“程序调接口”物理隔离更安全。

---

### Q24：什么是「Next.js 同源转发」？配了 Nginx 后还需要 Next.js 转发吗？

#### 1. 什么是「同源」与「同源转发」？
浏览器的安全铁律：**协议（http/https）+ 域名/IP + 端口号** 三个完全一样才算“自家人（同源）”；前端跑在 `localhost:3000`、后端跑在 `localhost:8000`，端口号不同就被浏览器当成“跨域”，会触发繁琐的 CORS 限制和 Cookie 传不过去的玄学 401。

**Next.js 同源转发**就是：浏览器永远只请求前端自己的地址（`http://localhost:3000/api/...`），Next.js 服务端充当“门口前台”，看到 `/api/*` 就自己在内网转手发给 FastAPI（`http://127.0.0.1:8000/api/...`），再把响应原样传回给浏览器。对浏览器来说全程 100% 同源，Cookie 自动携带零折腾。
- *(避坑细节：普通 Next.js 静态 `rewrites` 有时会缓冲流式响应影响 AI 打字感，因此实际用轻量流式代理路由 `app/api/[...path]/route.ts` 原样透传 `ReadableStream` 和 `Set-Cookie`，确保 SSE 步骤毫秒级实时推送。)*

#### 2. 配了 Nginx 之后还需要 Next.js 转发吗？
**不需要了！** 因为前端代码只写相对路径 `/api/v1/...`，同一套代码自动适配两种环境、一行不用改：
- **本地开发 / 内部小团队直跑（零 Nginx）**：`浏览器 ──▶ Next.js (:3000) ──▶ 内网转发 /api/* ──▶ FastAPI (:8000)`；
- **正式生产上线（挂 Nginx / 云网关管 HTTPS 证书）**：`浏览器 ──▶ Nginx (:443 HTTPS)`，由 Nginx 直接把 `/api/*` 拐给 FastAPI（省掉多绕一跳 Next.js，SSE 长连接更省资源），把页面请求给 Next.js。Next.js 里的转发路由在有 Nginx 时根本不会被触发，完全无害。

---

### Q25：什么是「防 CSRF 配套」？为什么说 `Bearer` 不会中 CSRF，钓鱼网站不能先偷 Token 再调接口吗？

这是两个常被混淆的攻击战场——**CSRF 是“偷不到钥匙、借你的手去按按钮”**，而**“把钥匙偷走”叫 XSS**：

#### 1. 钓鱼网站 `evil.com` 偷得到你的 Token 吗？
**偷不到！** 浏览器有严格的**同源隔离墙**：`evil.com` 的代码绝对读不到 `datapilot.com` 里的任何数据（无论是 Cookie 还是 `localStorage` 里的 Token，它一个字都看不见）。

#### 2. 那既然都偷不到，为什么 Cookie 会中 CSRF，而 `Bearer` 不会？
- **Cookie 会中 CSRF（借刀杀人）**：假如你是 DataPilot 管理员，开着系统没退出，在隔壁标签页误点了钓鱼网页 `evil.com`。`evil.com` 里藏了一个自动提交的隐形表单，偷偷往 `POST https://datapilot.com/api/v1/admin/users/坏人/approve` 发请求。虽然坏人不知道你的 Cookie，但浏览器有个历史“热心肠”——发请求时会**自动把你存着的 Cookie 偷偷捎上去**，门卫误以为是你本人点的批准！
- **`Bearer` 不会中 CSRF**：浏览器绝不会帮任何网站自动填 `Authorization: Bearer` 头，必须靠网页 JS 自己读出 Token 填进去；外站 `evil.com` 既偷不到 Token 就填不进去，所以天然免疫 CSRF。

#### 3. 那坏人什么时候真能“偷走你的 Token”？（XSS 攻击）
当黑客把一段恶意 JS 注入到了 **DataPilot 自己网页里面**（此时恶意代码已经在“自家屋里”了）：
- 如果你用 `Bearer` 且把 Token 存在 `localStorage`：屋里的恶意 JS 一行 `localStorage.getItem(...)` 就把**明文 Token 整个偷走**带回老家；
- 如果你用 **`HttpOnly Cookie`**：哪怕屋里真混进了恶意 JS，浏览器也死活不让 JS 读取 `HttpOnly Cookie`，**凭证本身偷不走**！

#### 4. DataPilot 的「三道锁」完整防线（对用户完全无感）
1. **`HttpOnly Cookie`** → 防 **XSS** 偷凭证（JS 读不到）；
2. **`SameSite=Lax` + 写接口（POST/PUT/PATCH/DELETE）校验同源 `Origin` 与自定义暗号头 `X-Requested-With: DataPilot`** → 防 **CSRF** 借刀杀人（`SameSite=Lax` 让跨站提交根本不带 Cookie；双重保险校验来源和外站表单绝对伪造不了的自定义头，不符直接 403 拦死）；
3. **PG 查表验不透明 Session** → 管理员点禁用或改 RLS 权限，下一毫秒立即踢下线/生效。
