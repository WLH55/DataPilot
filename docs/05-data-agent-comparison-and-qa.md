# 四大企业级 Data Agent 横向对比与核心机制问答录

> **关联前置深度调研**：
> - [01-cappy-deep-research.md](./01-cappy-deep-research.md)（Cappy 26.4.0：Coding-Agent 文件循环 + 会话内存 DuckDB）
> - [02-agentic-bi-deep-research.md](./02-agentic-bi-deep-research.md)（Agentic BI：语义/数据双平面 + 9 步确定性状态机 + 五层硬护栏）
> - [03-qwenpaw-data-2.0-deep-research.md](./03-qwenpaw-data-2.0-deep-research.md)（QwenPaw-Data 2.0：双时间尺度 + 四图作用域本体 + Skill-Hub + Self-Judge + RSI）
> - [04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)（NVIDIA Auto-Ontology v1.4.0：两阶段自动本体编译 + 零前置 Schema 四大确定性护栏）
>
> **文档说明**：本文汇总了针对上述四大项目的**全局横向对比（生态位、优缺点、五大共同点、六大核心分歧）**、**面向 Apache Doris + Google 产品数据场景的 DataPilot 融合蓝图**，以及关于 **NVIDIA 自动语义编译原理** 与 **dbt MetricFlow 用法 / Doris 方言限制 / Agentic BI 弃用原因** 的深度问答。

---

## Q1：Cappy、Agentic BI、QwenPaw-Data 2.0 与 NVIDIA Auto-Ontology 这四个项目各有什么优缺点？共同点和不同点是什么？

### 1.1 全景生态位：它们分别卡住了 Data Agent 生命周期的哪一环？

这四个项目看似都在解决“自然语言查数与分析”，实则各自打穿了企业 Data Agent 从 **Day 0 冷启动** 到 **Day 30+ 持续演进** 流水线上的四个不同阶段：

```mermaid
flowchart LR
    subgraph D0["Day 0：脏数仓冷启动建语义"]
        N0["NVIDIA Auto-Ontology<br/>1000行采样自动编译草稿<br/>识破归档表 · 反巧合实测外键"]
    end

    subgraph D1["Day 1：单次查数零幻觉防算错"]
        A1["Agentic BI & Auto-Ontology<br/>0-Token 确定性 sqlglot 硬护栏<br/>防扇出翻倍 · 防空结果 · 成本熔断"]
    end

    subgraph D2["Day 2：跨源二次计算与深度归因"]
        C2["Cappy 26.4 & QwenPaw-Data 2.0<br/>会话内存 DuckDB 跨源二次 Join<br/>Skill-Hub 归因 SOP · Self-Judge 审证据"]
    end

    subgraph D30["Day 30+：多团队治理与跨任务进化"]
        Q3["QwenPaw 2.0 & Auto-Ontology<br/>KG/MG/UG 三层作用域隔离<br/>无外键漂移快照 · RSI / 双臂消融账本"]
    end

    D0 --> D1 --> D2 --> D30
```

如果投射到 **“知识构建自动化/演进能力（纵轴）” × “编排形态：强护栏确定性取数 vs 多步深加工归因（横轴）”** 的二维象限中：

```text
                       ▲ 自动化本体编译 / 跨任务动态进化
                       |
   [NVIDIA Auto-Ontology v1.4]         |         [QwenPaw-Data 2.0]
   * 两阶段采样自动编译本体草稿         |         * 四图本体(KG/MG/UG)三层作用域隔离
   * 零前置Schema + 四大0-Token代码硬闸 |         * Skill-Hub方法解耦 + Self-Judge + RSI
   * 止步于可信取数底座，缺二次深加工   |         * 顶层设计最完备，但图库与五大基建极重
                       |
 ◀ 强代码护栏/确定性取数 +---------------+---------------- 多步归因/跨源二次深加工 ▶
                       |
   [Agentic BI (NewtonData)]           |         [Cappy 26.4.0]
   * 语义/数据双平面 + 9步固定状态机    |         * Git Markdown + index.md 零向量库部署
   * 五层sqlglot护栏 + Fail-Closed拒答 |         * 远程数仓 + 内存DuckDB query_id二次Join
   * 管道僵硬(一问一SQL)，人工写YAML重  |         * 缺语义/扇出护栏，算错口径不报错就放行
                       |
                       ▼ 人工编写文件静态维护 (Git MD / YAML)
```

---

### 1.2 四个项目的优缺点与适用主场速查总表

| 项目 | 最强护城河（核心优点） | 客观硬伤（核心缺点） | 最佳适用场景与借鉴定位 |
| :--- | :--- | :--- | :--- |
| **Cappy 26.4.0** | 1. **零向量库极简部署**：Git Markdown + `index.md` 人机共读，完全免去向量库/图库运维<br/>2. **内存 DuckDB 二次计算**：每次远程 SQL 结果变成 `query_id` 本地表，可与上传 CSV/Excel 毫秒级二次 Join<br/>3. **工程体验极细腻**：工具双份输出（40行给模型/全量给前端）、SSE 断线后台继续落盘、90天摩擦聚类自动提 PR | 1. **无业务口径与扇出护栏**：只做正则防写校验，Join 算翻倍或错用 `AVG(roas)` 照样出图<br/>2. **千表规模召回受限**：表上千、黑话与列名脱节时纯 `index.md + grep` 吃力<br/>3. **MetricFlow 方言受限且内部约定割裂**：不支持 Doris；CLI `RULES.md` 与后端 `agent.md` 存在迁移不一致 | 中小规模数仓（`< 100` 表）、重度依赖**多查询结果拼接 + 本地业务表格混合二次加工**的敏捷分析工作台 |
| **Agentic BI**<br/>*(NewtonData)* | 1. **强合规确定性**：语义平面（Git YAML）与数据平面物理隔离，9 步固定 `StateGraph` 100% 可审计<br/>2. **五层确定性护栏 + 局部回退**：覆盖语法、黑名单、AST 列白名单、口径绑定与 `EXPLAIN` 500G 成本闸，仅局部回退重写 SQL<br/>3. **三档失败处置**：3 次打回直接 `Fail-Closed` 拒答；SQL 缓存命中仍强制重过五层护栏 | 1. **单向管道过刚**：锁死“一问一 SQL”，无法应对“看结果→提新假设→再查新表”的多步异动归因<br/>2. **冷启动全靠人肉**：手工编写 9 类 YAML 与人工标注 Join Cost 边权，初期建档成本极高<br/>3. **缺证据逻辑审校**：拦不住“拿两份正确数字强行编造因果归因结论” | 医药商业化、金融财务、高管法定报表等**宁可拒答也绝不允许口径漂移**的受控指标问答网关 |
| **QwenPaw-Data 2.0** | 1. **双时间尺度建模**：严格区分任务内状态步进（$x_{t,s} \to x_{t,s+1}$）与跨任务底座升级（$\mathcal{H}_t \to \mathcal{H}_{t+1}$），单次纠偏绝不直接污染全局<br/>2. **事实与套路解耦 + 三层作用域**：`DataBridge` 隔离全局口径与部门/个人偏好（`UG`），`Skill-Hub` 沉淀跨业务通用分析 SOP<br/>3. **`Self-Judge` 独立审证据链**：独立推理上下文拦截“重叠均值相加”“时间重合=因果贡献”等逻辑谬误 | 1. **基建体量极重**：四图 Cypher 本体库 + 五大演进基础设施（A–E）对中小数据团队是运维重负<br/>2. **部分演进环尚处分阶段落地**：报告坦承自动化用例构建、图与代码协同发版仍属 `Proposed` 演进目标<br/>3. **缺前置 0-Token 数仓物理硬闸**：靠大模型做 Judge 延迟与成本高，挡不住慢无分区 SQL 先打爆 MPP 内存 | 多部门共用同一数仓（需严格隔离财务/运营/产品各自看数偏好）、且有大量**“为什么指标波动”深度归因报告**需求的企业平台 |
| **NVIDIA Auto-Ontology**<br/>*(`v1.4.0`)* | 1. **脏库自动冷启动天花板**：两阶段采样自动编译本体，自动剥离归档影子表、用反小整数巧合守卫 + 实测 `JOIN` 探针发现隐式外键<br/>2. **零前置 Schema + 四大 0-Token 代码硬闸**：`Not-in-View` 禁盲猜表、`distinct_ratio < 1.0` 基数证明防扇出翻倍、空结果三级探针+反 `SELECT NULL` 作弊、执行后数字溯源<br/>3. **无外键漂移快照 + 开放生态**：底层列删改自动标红 `incompatible`；支持 Apache Ossie 双向互通、OAuth 零密钥 MCP 与双臂 `fixed/broke` 消融账本 | 1. **定位止步于“可信取数底座”**：无本地 DuckDB 跨查询二次加工，也无 `Skill-Hub` 式的业务异动拆解 SOP 库<br/>2. **无动态行级权限（RLS）改写**：仅区分 `admin/viewer` 两档角色，PII 标签只脱敏采样值而不动态注入行级租户过滤<br/>3. **多步探测延迟偏长**：零前置 Schema 多轮 ReAct 探测端到端常在十余秒至数十秒级 | 缺乏外键与文档的**百/千表级历史遗留数仓冷启动**，或作为全公司 Cursor / Claude / 自研 Agent 统一接入的 **MCP 权威语义网关** |

---

### 1.3 五大底层共同点（四个项目不约而同收敛出的行业铁律）

1. **彻底放弃“裸 DDL 一把塞进 Prompt 的纯 NL2SQL”，全面转向“业务语义/本体层先行”**  
   四家都认定物理表结构（`information_schema`）不包含业务潜规则（如“有效用户”“净收入”），大模型靠预训练世界知识绝对猜不出来，必须在物理表之上架设结构化的业务术语、指标公式与连接关系层。
2. **治理写与在线读严格物理隔离 + 人类专家 `Certified` 盖章不可替代**  
   没有任何一家允许在线问数 Agent 直接改写公共业务知识库：Cappy 锁死只读 `read-worktree`；Agentic BI 走离线 Git PR；QwenPaw 强制 Scoped Review 后发布；Auto-Ontology 哪怕自动编译完草稿，也要求人类专家点击 `Certify` 盖章并加锁保护。
3. **核心安全规则全部从“Prompt 劝诫”下沉为“循环外确定性代码”**  
   Auto-Ontology 源码直接指出“往生成 Prompt 堆规则每次都会降准确率”。只读 AST 门禁、表视野白名单、防死循环停止条件、返回行数截断（40~100 行），四家全部靠确定性代码硬卡。
4. **“诚实拒答 / 暴露证据边界”优先级高于“讨好式给完整答案”**  
   Agentic BI 护栏 3 次不过直接返回“无法安全回答”；Auto-Ontology 用 `check_answerable` 算出实体覆盖度不足直接告知缺数据，二次提交常量空结果强制公开打标 `snapshot=True`；QwenPaw `Self-Judge` 强制将缺少底层交易台账支撑的事件关联降级为“待核实线索（Lead）”。
5. **全面拥抱 MCP 协议与“历史轨迹驱动”的离线评测演进**  
   四者全部原生支持 MCP 接口，并建立了从线上轨迹反哺系统的离线闭环（Cappy 90 天差评提 PR、Agentic BI 认证 Few-shot、QwenPaw RSI 评测回归、Auto-Ontology NeMo Gym 双臂 `fixed/broke` 消融）。

---

### 1.4 六大核心不同点（四大流派的工程路线分歧）

| 核心架构切面 | Cappy 26.4.0 | Agentic BI | QwenPaw-Data 2.0 | NVIDIA Auto-Ontology |
| :--- | :--- | :--- | :--- | :--- |
| **① 语义资产冷启动** | CLI 渲染表结构 Markdown 骨架，指标与剧本靠人工写 | 纯人工编写 9 类三层 YAML 资产与人工 Join Cost | 从文档/ETL/聊天构建四图（KG+逻辑/物理MG+UG），人审发布 | **两阶段自动采样编译初稿**（反巧合外键+清影子表+挖历史SQL），人只盖章 |
| **② 上下文注入与检索** | 零向量库，每次预塞 `index.md` 目录索引，模型用 `grep/read` 翻文件 | `R/V/G/D` 四引擎并发召回 + Steiner 树求最小代价连接子图 | 不预塞全图，Host 按需通过 MCP 搜索入口 + Cypher 图遍历 | **初始零 Schema**，调 `retrieve` 五路确定性召回；**未检索过的表直接拦截 (`Not-in-View`)** |
| **③ 编排控制流** | 开放 `ToolLoopAgent` + 外置 5 条纯函数停止条件 | **9 步固定 `StateGraph`**（7 路确定性条件路由，弃用自由 ReAct） | Host 动态任务规划 + **`Skill-Hub` 四级分析方法 SOP 树** | **纯 Python 原生单循环 ReAct**（确保线上轨迹与 NeMo Gym RL 训练字节级一致） |
| **④ 护栏与裁判哲学** | 正则剥注释检查 `SELECT/WITH` 防写 + 表级权限 | **五层 `sqlglot` AST + `EXPLAIN` 成本硬闸**（0-Token 确定性） | **独立上下文大模型 `Self-Judge`**（审查人群粒度与因果证据充分性） | **四大 0-Token 统计/AST 代码硬闸**（视野门禁 / 基数证明防扇出 / 空结果三级探针 / 数字溯源） |
| **⑤ 计算与二次加工** | **远程数仓 + 会话内存 `:memory:` DuckDB**（跨 `query_id` 与本地 CSV 混查） | 按返回行数（200行阈值）确定性分流代码解释器与预置 ML 算子 | 远程 SQL + Python 沙箱 + **`Data-Native` 显式数据对象依赖 DAG 局部重算** | 源库直连只读执行（单轮 `≤10` 次），可选 DuckDB + PQL 调 KumoRFM 做图预测 |
| **⑥ 漂移检测与跨任务升级** | 定时 40 步只读 Agent 扫 90 天点踩与报错，自动提 GitHub 文档 PR | SemVer 强制升版 + 人工三级审批 `certified` 进入动态 Few-shot | **RSI 三路径 + 五大基建（A–E）**，按全局/部门所有权分级评测发版回滚 | **无外键解耦审查表（列删改自动标红 `incompatible`）** + 双臂 `fixed/broke` 翻转账本 |

---

## Q2：英伟达 Auto-Ontology 的“自动编译（Semantic Compilation）”到底编译的是什么？

### 2.1 一句话破除词义误区

做数据开发的同学看到“编译”，第一反应往往是像 `dbt MetricFlow` 那样“把指标配置编译成一条去执行的 SQL”。

**英伟达的“语义编译”完全不是编译 SQL！它做的是“逆向知识编译”**：
- **编译输入（Raw Source）**：数仓里冷冰冰、缩写满天飞、没建物理外键的 **`裸表结构 (DDL)` + `每表抽样 1,000 行真实数据` + `数仓历史查询 SQL 日志`**；
- **编译输出（Compiled Target）**：一套写入 PostgreSQL + `pgvector`（也可一键导出为 Apache Ossie 标准 YAML 三件套 `ontology.yaml / semantic_model.yaml / mapping.yaml`）的 **《结构化六要素业务本体活字典》**。

---

### 2.2 以 Apache Doris + Google Play 订单裸表为例：编译前 vs 编译后

假设你的 Doris 库里有下面几张典型的“半生不熟”物理表和一条历史查询：

```sql
-- 【编译前：Doris 里的原始裸素材】
-- 1. 裸表结构（无任何 FOREIGN KEY 约束，混着一张旧备份表）
dwd_gp_ord_di  (oid, cid, sts, amt_usd, pay_dt, _etl_ts)
dwd_gp_ord_bak (oid, cid, sts, amt_usd, pay_dt)           -- 迁移留下的死备份表
dim_gg_camp    (camp_id, ch_name, country)

-- 2. 抽样 1,000 行真实数据特征
-- sts 值域: [1, 2, 3]  |  camp_id 值域: [1 .. 5000]  |  pay_dt 样本: '20261201'

-- 3. 历史跑过的报表 SQL 日志
SELECT cid, SUM(amt_usd) FROM dwd_gp_ord_di WHERE sts = 2 GROUP BY cid;
```

如果不做编译直接把上面这堆裸表喂给大模型，模型极易连错 `_bak` 备份表、把订单状态 `sts (1,2,3)` 误判成指向广告系列 `camp_id (1..5000)` 的外键、还会漏掉 `sts = 2`（已支付）口径。

经过 Auto-Ontology 的 **`run_semantic_compilation` 两阶段编译器** 扫描后，会自动编译产出以下 **4 类核心结构化资产**（外加 `halfvec(2048)` 向量索引与 `pg_trgm` 索引）：

```yaml
# 【编译后产物 1：Term（业务术语卡片）+ 影子归档表主键剥夺】
Term: "Google Play Order"
  bound_table: dwd_gp_ord_di
  description: "Google Play 商店内购交易订单明细"
  synonyms: ["充值订单", "GP付费单", "IAP流水"]
  pruned_columns: ["_etl_ts"]          # 自动识别技术废列标记 is_not_useful 隐藏

Shadow_Table_Demotion:
  table: dwd_gp_ord_bak
  action: "剥夺自身主键属性，改挂 method='extension_key' 指向主表 dwd_gp_ord_di"
  effect: "全库外键在图结构上永远不会误连到 _bak 备份表"

# 【编译后产物 2：ColumnAttribute（带真实统计铁证的列属性）】
ColumnAttributes:
  - column: oid
    distinct_ratio: 1.00               # 唯一键铁证！在线查数时供 fanout.py 护栏证明是否发生 Join 翻倍
  - column: pay_dt
    format: "YYYYMMDD"                 # 用 Python strptime 跑通 100% 200个非空样本才落库，零正则瞎猜
  - column: sts
    sample_values: [1, 2, 3]
    distinct_ratio: 0.003

# 【编译后产物 3：Semantic FK（过完反巧合守卫 + 真实 SQL JOIN 验过血的语义外键）】
Rejected_Coincidence_FK:
  edge: "dwd_gp_ord_di.sts -> dim_gg_camp.camp_id"
  reason: "sts=[1..3] 虽 100% 落在 [1..5000] 内，但目标区间填充率 ≥90% 触发『稠密小整数统计巧合守卫』直接踢除！"

Verified_Semantic_FK:
  edge: "dwd_gp_ord_di.cid -> dim_gg_camp.camp_id"
  method: "value_confirmed"
  containment: 0.98
  join_verified: true                  # 编译器真的往库里发了一条 SELECT ... JOIN ... 探针，确认返回 >0 行才落库！
  use_in_join_paths: true

# 【编译后产物 4：SQLAttribute（从历史 SQL 抠出来的候选指标公式草稿）】
SQLAttribute:
  name: "Valid IAP Revenue USD"
  host_term: "Google Play Order"
  source: "sql_history"                # 由 sqlglot[c] 解析历史查询 AST 提炼
  expression: "SUM(dwd_gp_ord_di.amt_usd) WHERE dwd_gp_ord_di.sts = 2"
  certified: false                     # 草稿态 -> 数据开发在网页核对后点一下 [Certify] 即变成权威金标口径
  review_snapshot_hash: "sha256(...)"  # 存入无外键解耦审查表，日后底层删列/改类型自动标红 incompatible
```

---

### 2.3 为什么叫“两阶段编译（Pass 1 + Pass 2）”？

它的流水线严格对应传统编程语言编译器的 **“单文件语法解析（Pass 1） $\to$ 跨文件全局符号链接（Pass 2）”**：

```mermaid
flowchart LR
    subgraph P1["Pass 1：单表并发局部探查 (3 Workers + 顺序提交队列)"]
        S1["抽样 1000 行 (连续3表超时自动熔断)"] --> S2["算 distinct_ratio · 查全表空列 · 100% strptime 验日期"]
        S2 --> S3["LLM 生成单表核心 Term、同义词与列描述，剪除垃圾列"]
    end

    subgraph P2["Pass 2：跨表全局关系消歧与历史挖矿"]
        G1["双层影子表隔离<br/>前缀家族 OLD/NEW + 归档表主键降级"] --> G2["语义外键推断<br/>向量召回 + 反小整数巧合守卫 + 实测 SQL JOIN 探针"]
        G2 --> G3["sqlglot[c] 挖历史 SQL 指标 + 8B Reranker 归属桥接表指标"]
    end

    P1 --> P2
```

**工程体感价值**：以前在 Agentic BI 或 Cappy 里，100 张表需要数据开发手写两周 YAML；Auto-Ontology 的编译器花十几分钟自动替你完成 **80% 的脏活累活（连线验血、清备份表、算基数、抠公式草稿）**，你只需要上去审核点 `Certify` 盖章最后那 20% 的核心业务口径。

---

## Q3：`dbt MetricFlow` 怎么使用？为什么说不支持 Doris？Agentic BI 为什么明确不采用它？

### 3.1 `dbt MetricFlow` 怎么使用？（正向确定性 SQL 编译器）

与英伟达“逆向抽字典”相反，`dbt MetricFlow` 是**正向的确定性 SQL 编译器**。在线查数时**严禁大模型写 SQL**，大模型只负责挑选“指标名 + 维度名 + 过滤条件”填进 JSON，由 MetricFlow 按关系代数编译出唯一确定的 SQL。

在不购买商业版 dbt Cloud 的前提下，像 Cappy（第 21 章）那样本地白嫖开源 `dbt-metricflow` 只需四步：

1. **Step 1 编写语义模型与指标 YAML（外加一张 `metricflow_time_spine` 连续日历表）**：
   ```yaml
   # 示意：dbt models/semantic_models.yml
   semantic_models:
     - name: google_ads_spend
       model: ref('dws_google_ads_daily')
       defaults: { agg_time_dimension: dt }
       entities:
         - { name: campaign_id, type: primary }
       dimensions:
         - { name: dt, type: time, type_params: { time_granularity: day } }
         - { name: country, type: categorical }
       measures:
         - { name: ad_spend_usd, agg: sum, expr: cost_usd }

   metrics:
     - name: roas
       type: ratio                     # 声明为比率指标：编译器会自动分开聚合分子分母再 JOIN 相除！
       type_params:
         numerator: iap_revenue_usd
         denominator: ad_spend_usd
   ```
2. **Step 2 离线生成语义清单**：本地执行 `dbt parse`，产出一份静态的 `target/semantic_manifest.json`。
3. **Step 3 Agent 在线只传 JSON 参数（不碰物理表名与 SQL）**：
   ```json
   {
     "metrics": ["roas"],
     "group_by": ["campaign_id__country", "metric_time__week"],
     "where": ["{{ Dimension('campaign_id__country') }} = 'US'"],
     "start_time": "2026-12-01",
     "end_time": "2026-12-17"
   }
   ```
4. **Step 4 Python 内存纯编译吐出 SQL**：后端调用 `MetricFlowEngine.explain(request)`（Cappy 专门注入了一个所有执行方法都抛 `NotImplementedError` 的 `_CompileOnlySqlClient`，确保 MetricFlow 碰不到数据库密码），直接拿到编译好的多 CTE 防翻倍 SQL 字符串，再交给自己的数仓执行器去跑。

---

### 3.2 为什么说它不支持 Apache Doris？（拆穿 `dbt-doris` 的常见误区）

很多工程师看到社区有 SelectDB/VeloDB 维护的 `dbt-doris` 插件，就以为 MetricFlow 也能跑 Doris——其实 **`dbt Core 跑 ETL` 与 `dbt MetricFlow 编译指标` 是两套完全独立的底层机制**：

```mermaid
flowchart TB
    subgraph T1["通道 A：dbt Core 跑 ETL（社区 dbt-doris 支持 ✅）"]
        direction LR
        E1["人手写好 Doris SQL + Jinja 模板"] --> E2["dbt Core 仅做字符串替换"] --> E3["经 MySQL 协议发给 Doris 建表/跑批"]
    end

    subgraph T2["通道 B：dbt MetricFlow 语义层编译（上游无 Doris 渲染器 ❌）"]
        direction LR
        M1["JSON 参数 (metrics, group_by)"] --> M2["DataflowPlan 抽象语法树"]
        M2 --> M3["SqlPlanRenderer 方言渲染器<br/>(仅内置 8 种欧美数仓方言!)"]
        M3 -->|"传入 doris / mysql / clickhouse"| M4["直接抛 SemanticLayerError 拒绝编译"]
    end
```

- **源码硬限制**：在 MetricFlow 里用户根本没写 SQL，编译器必须自己根据目标数据库方言渲染复杂的时间截断（`DATE_TRUNC`）、连续日历补零关联、`FULL OUTER JOIN` 与累计窗口函数。翻看上游 `metricflow` 源码及 Cappy 的 `METRICFLOW_DIALECTS` 字典，**内置渲染器一共只支持 8 种方言**：
  `Snowflake`、`BigQuery`、`Databricks`、`Redshift`、`Postgres`、`DuckDB`、`Trino`、`Athena`。
- **Apache Doris、ClickHouse、MySQL 均无原生渲染器**。哪怕你强行用“先伪装成 `duckdb` 方言编译出 SQL，再用 `sqlglot.transpile(sql, read='duckdb', write='doris')` 二次转译”的野路子绕行，一旦遇上复杂时间粒度偏移和特殊窗口函数，依然极易触发 Doris 语法报错。

---

### 3.3 Agentic BI 为什么评估一周后明确弃用 `dbt Semantic Layer / Cube`？

在 Agentic BI 第 40.5 节中，作者给出了核心论断：**“dbt Semantic Layer 和 Cube 是优秀的『BI 语义层』，但不是『AI 语义层』。”** 结合我们调研的四个项目，弃用它的根因有四条：

| 维度 | `dbt MetricFlow`（面向 BI 看板下拉框） | `AI 原生语义层`（Agentic BI / 小红书 / DataPilot） | 为什么对你的 Doris + Google 场景决定生死？ |
| :--- | :--- | :--- | :--- |
| **1. 业务黑话与同义词（L2 术语层）** | **缺失**。只有 `metrics` + `dimensions` 两层，只认精确英文 ID，听不懂“阿司匹林=ASA”或“买量回本率=ROAS”。 | **一等公民**。独立维护 `Term` 术语与同义词、枚举维值映射，先对齐黑话再绑定指标。 | 运营和产品同学提问全是口语简称，没有术语同义词层连指标都召回不到。 |
| **2. ETL 生态绑定成本** | **极重**。团队如果不用 dbt 做 ETL（比如用 Glue / DolphinScheduler / Spark 写 Doris），还得专门维护空壳 dbt 工程与 `time_spine` 表。 | **零生态绑定**。纯 Git YAML + Python `sqlglot`，不挑任何上游 ETL 调度工具与底层数据库。 | 你们刚搭好 Doris 拉 Google 数据，完全没必要为了指标管理背上一套空 dbt 工程包袱。 |
| **3. 跨表安全红线与 Few-shot（L3 规则层）** | **无处安放**。只能把过滤条件死写进单个指标里，存不了“禁止跨区汇总”“必带 `dt` 分区”等全局规则和问答 SQL 范例。 | **双端联动消费**。`business_rule` 既在生成前注入 Prompt，又在生成后直接驱动 `sqlglot` AST 硬护栏拦截。 | Doris 最怕漏写 `dt` 日期分区扫爆全表，这类物理保护规则必须由 AI 语义层与护栏联动卡死。 |
| **4. 长尾即席探索弹性** | **边界外一刀切罢工**。只要业务追问一个未提前写进 `semantic_models` 的明细列，立刻报 `422` 无法查询。 | **主支线平滑回退**（高德同款架构）：核心指标走认证公式保 100% 一致，长尾归因无缝退回受 AST 硬护栏保护的自由 SQL。 | 做异动归因时经常要临时下钻看未建模的原始维度，纯 MetricFlow 独占模式会把探索路堵死。 |

---

## 附录：给 DataPilot（Apache Doris + Google 产品数据）的四方吸收定型结论

把四个项目加在一起看，你在 **Python 3.12 + Apache Doris** 上构建开源企业级 `DataPilot` 的最优路径已经非常清晰——**彻底跳过 `dbt MetricFlow` 和重型 `Neo4j` 图数据库**，直接取四家之长拼出最精悍的组合：

1. **取 NVIDIA Auto-Ontology 的“冷启动起草 + 0-Token 护栏 + 漂移指纹”**：写一个 `datapilot draft` CLI，对 Doris 表做 1,000 行采样，自动推断 `distinct_ratio`、剔除备份表、实测 `JOIN` 探针生成初始 YAML 草稿，并实装 `Not-in-View`、基数证明防 Fan-out 翻倍、空结果三级探针与无外键 Schema 漂移指纹。
2. **取 Agentic BI 的“Doris 专属五道硬闸 + 局部回退 + Fail-Closed”**：用原生支持 Doris 方言的 `sqlglot(dialect="doris")` 毫秒级强制检查 `dt` 分区裁剪、拦截 `AVG(roas)` 非可加错误与 `EXPLAIN` 超额扫描，核心报表模式下 3 次不过直接诚实拒答。
3. **取 Cappy 的“Git 文件化底座 + 会话内存 DuckDB 二次计算 + 双份输出”**：Doris 负责亿级 Google 明细按分区粗筛聚合，返回的 `query_id` 自动进进程内 `:memory:` DuckDB 支持跨查询与本地 CSV 排期表毫秒级二次 Join，且只喂给大模型前 40 行摘要。
4. **取 QwenPaw-Data 2.0 的“三层作用域隔离 + Skill-Hub 归因 SOP + Self-Judge + 基准回归”**：用 Git 目录隔离 `enterprise/`（全公司认证口径）与 `workspaces/`（投放/产品团队看数偏好）；把你的报表归因经验写成不绑表名的 `Skill-Hub` Markdown SOP；在输出归因报告前过一道独立 `Self-Judge` 防胡乱归因，改动经 `pytest -m eval` 输出 `fixed/broke` 翻转账本后再合并发布。
