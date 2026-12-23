# DataPilot 语义层详细设计草案与核心 Q&A

> **文档定位**：承接四大项目源码核验结果与“纯编译型语义层”方案剖析，沉淀 DataPilot **语义层（Layer 1）重新设计的详细方案草案**以及讨论中确认的 **8 个关键 Q&A**，作为后续正式发起 OpenSpec 变更（`/opsx-propose`）的设计基线。  
> **状态**：设计草案（待最终拍板 SQL 生成范式等分支后转入 OpenSpec 规格与实施）  
> **关联文档**：[06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md) · [07-datapilot-architecture-decisions.md](./07-datapilot-architecture-decisions.md) · [08-datapilot-project-structure-and-tech-stack.md](./08-datapilot-project-structure-and-tech-stack.md) · [09-semantic-layer-four-projects-source-analysis.md](./09-semantic-layer-four-projects-source-analysis.md)

---

## 一、设计目标与核心边界

结合 `tianji_bi` 数仓的实际形态（同一个“广告消耗”，实时看板查 Doris `ads_google_ads_realtime_daily`，素材模块查 `mv_ads_material_performance`，经营月报查 MySQL `google_ads_ad_group_country_daily`），本次语义层重设计锚定 5 个硬目标：

1. **报表模块强隔离，绝不串表**：把“报表模块 / 业务域（`domain`）”做成一等公民；检索和护栏视野在 Top-K 截断前按模块硬过滤，杜绝查“实时看板”时串到“经营月报”或“IAA 专项”的表。
2. **显式表关联，严防扇出翻倍**：只允许走已登记（或经实库探针验证后人工确认）的两两关联边；多跳链式查询由系统自动寻路，禁止逆向穿过公共维表造假边，双事实表鸿沟陷阱强制预聚合或本地 DuckDB 二次 Join。
3. **三角色低负担、界面友好维护**：机器干 70% 的脏活累活，数仓定骨架与公式，业务填人话与黑话，告别手写大段 YAML/JSON。
4. **单库 PostgreSQL 17 极简底座（遵循 [ADR-02](./07-datapilot-architecture-decisions.md)）**：零 Neo4j、零 Milvus、零 ORM，业务配置与检索索引同库事务强一致。
5. **“后厨”与“前厅”视角彻底隔离**：AI 写 SQL 时看得到当前模块的物理表与合法 Join；呈现给业务用户的正文、表头与图表统一翻译成业务语言，物理表名与英文字段名默认隐藏。

---

## 二、谁来维护与前端友好交互设计

### 2.1 三角色分工表

借鉴 Cappy 的“机器自动区 / 人工手写区分离”、NVIDIA 的“自动起草 + 漂移告警”与 QwenPaw-Data 的“业务域分层”，把维护成本拆解到最合适的角色：

| 维护角色 | 负责维护什么 | 不需要做什么 |
| :--- | :--- | :--- |
| **系统自动探查（机器，约 70%）** | 定时读取只读数仓 DDL（主键、分区键、字段类型、原始注释）、抽样高频枚举值（如国家码、项目名）、生成结构指纹并在底层改表时标红告警 | 绝不覆盖人工写好的中文说明、指标公式和业务规则 |
| **数仓 / 数据开发（技术 Owner）** | 把表划进对应的**报表模块**；勾选确认**哪两张表能 Join**（含 `N:1`/`1:1`/禁止直连）；审核复杂指标计算公式与必带过滤条件；处理改表漂移告警并点击**认证发布（Certified）** | 不必替业务背所有口语黑话和日常运营事件 |
| **业务 / 数据分析师（业务 Owner）** | 给字段和指标起中文业务名、加黑话同义词（如“买量回本 = ROAS”）；写大白话排坑提醒（如“近 7 天归因未成熟”）；把好用的问法收藏成黄金案例 | **完全不用碰 SQL 建表语句或 YAML 配置文件** |

### 2.2 前端 6 大核心界面设计

设计原则：**按“报表模块”组织，向导式点选 + 表单卡片 + 实时试跑校验，绝不让用户手写代码或配置文件。**

1. **报表模块大盘（卡片视图）**
   - 像文件夹一样列出「实时看板」「素材分析」「IAA 专项」「经营月报」等模块卡片；每张卡片直接显示已接入表数、已认证指标数以及底层改表漂移告警红点。
   - 点进某个模块后，只看到并维护本模块自己的资产，保持心智隔离。
2. **数据表接入：一键同步 + 勾选入模块**
   - 点击「从数据源同步」→ 勾选要加入当前模块的表 → 系统自动拉取字段、主键、分区与采样值，并由 AI 预填中文业务名草稿。
   - **折叠技术列，突出业务列**：默认表格只展示「中文业务名 | 业务说明 | 同义词标签 | 隐私脱敏（开关） | 示例数据预览」；物理列名、物理数据类型折叠在次级详情中。
3. **表间关联（Join）：可视化下拉配对 + 一键“实库测通”**
   - 无需手写 `ON a.x = b.y`；界面提供三列下拉框：`左表.字段` → `关系类型（多对一明细连维表 / 一对一 / 明确禁止直连）` → `右表.字段`。
   - 点击**「测试关联」**按钮，后端直接向数仓发送轻量 `JOIN` 探针，实时反馈“测试通过，可关联命中”还是“关联后为 0 行，请检查字段类型或值格式”。
4. **指标与多口径卡片**
   - 上半部分填业务人话：名称（如 `广告消耗`）、黑话标签（`花费`、`Spend`）、汇总防呆方式（大白话下拉：可直接累加 / 不可跨天累加 / 比率类分子分母重算 / 去重或分位等特殊聚合）。
   - 下半部分挂“数据来源（计算路径）”：选择本模块的表，填写聚合表达式和必带过滤条件，旁边提供**「试跑预览」**按钮（实时查 5 行验证公式无误）。
   - 保留 **Excel / YAML 批量导入导出**入口，方便数仓一次性初始化大批量表和指标。
5. **排坑规则便签与业务事件日历**
   - 规则页：选“适用模块/指标” → 填一句大白话规则（如“查询最近 7 天 ROAS 时，必须提醒用户归因数据尚未完全成熟”或“原币花费 `cost_micros` 需除以 1000000 折算”）。
   - 事件日历页：选起止日期 + 影响模块 + 一句话事件说明（**Phase 1 设为可选非必填**，后续按需对接发版 Webhook / 节假日 / 变更日志表自动同步）。
6. **静态体检 → 草稿认证发布与漂移红灯联动**
   - 任何修改先存为 `草稿（draft）`，点击**「认证发布（certified）」**前自动执行 4 项静态体检（引用完整性、同义词冲突检测、表达式语法白名单校验、权限声明完整性），全部通过才正式对在线问数生效。
   - 当底层数仓删列或改类型时，无外键快照表自动留痕并把受影响指标标红为 `incompatible`，提醒责任人修复，避免静默算错。

---

## 三、存储选型与 PostgreSQL 17 表结构设计

### 3.1 为什么只用一套 PostgreSQL 17？

遵循 [ADR-02](./07-datapilot-architecture-decisions.md)，语义层统一存储在 **PostgreSQL 17（启用 `pgvector` `halfvec` + `pg_trgm`）** 中，后端采用 **SQLAlchemy 2.0 Core（禁用 ORM）**：

- **零额外重型运维**：不需要再养 Neo4j 图库或 Milvus 向量库。
- **同库事务强一致**：改业务配置和刷新检索向量/索引在同一个 PG 事务里完成，彻底消除“配置改了、图库/向量库还没同步”的双写不一致风险。
- **寻路完全够用**：企业数仓语义层通常在几十到几百张表规模，单模块几十张表的 Join 最短路径在进程内存计算仅需 `< 0.1ms`。

### 3.2 四组核心表结构清单

```mermaid
flowchart TB
    subgraph G1["组 1: 模块与数据表"]
        D["semantic_domains (报表模块)"]
        DT["semantic_domain_tables (多对多绑定)"]
        T["semantic_tables (物理表/逻辑视图)"]
        C["semantic_columns (中文翻译/采样/PII)"]
        D --> DT --> T --> C
    end

    subgraph G2["组 2: 合法关联图"]
        J["semantic_joins (显式 Join 边/基数/实测标记)"]
    end

    subgraph G3["组 3: 业务口径与经验"]
        M["semantic_metrics (模块指标定义)"]
        R["semantic_metric_routes (表级公式/维度/必带过滤)"]
        BR["semantic_rules (白话排坑规则)"]
        EV["semantic_events (可选事件日历)"]
        VQ["semantic_verified_queries (认证黄金 SQL)"]
        M --> R
    end

    subgraph G4["组 4: 检索与漂移辅助 (系统自动维护)"]
        E["semantic_embeddings (halfvec 向量 + domain_id)"]
        VA["semantic_value_anchors (高频字面量锚点)"]
        RS["semantic_review_snapshots (无外键漂移快照)"]
    end

    T --> J
    D --> M & BR & EV & VQ
    R --> T
    D -. "硬过滤冗余列" .-> E
    C -. "采样枚举" .-> VA
    M & C -. "认证快照(无FK)" .-> RS
```

| 分组 | 表名 | 核心字段摘要 | 职责与解决的关键问题 |
| :--- | :--- | :--- | :--- |
| **1. 模块与数据表** | `semantic_domains` | `id`, `code`, `display_name`, `synonyms`, `description`, `status` | 一等公民报表模块边界（如 `realtime` 实时看板、`monthly_report` 经营月报） |
| | `semantic_tables` | `id`, `datasource_id`, `dialect`, `table_fqn` / `view_sql`, `table_role` (`fact`/`dimension`), `primary_key`, `grain` (业务粒度说明), `partition_column`, `rls_dimensions`, `schema_fingerprint`, `status` | 支持物理表与逻辑 SQL 视图，登记主键、业务粒度（有真实复合主键由系统自动生成草稿，代理主键/快照表/队列宽表由人工补全）、分区键、RLS 维度与结构指纹 |
| | `semantic_domain_tables` | `domain_id`, `table_id` | 多对多绑定：专表只归自己模块；`projects`、`country_info` 等公共维表可复用到多个模块 |
| | `semantic_columns` | `id`, `table_id`, `column_name`, `data_type`, `display_name` (中文业务名), `description`, `synonyms`, `additivity`, `is_primary_key`, `is_partition_key`, `is_time_column`, `is_pii`, `is_forbidden`, `sample_values` | 既是 AI 写 SQL 的字典（含半成品原料字段如 `cost_micros`，不直接作为成品指标暴露），也是**输出翻译成业务人话的唯一映射字典** |
| **2. 合法关联图** | `semantic_joins` | `id`, `domain_id` (可空=全局), `left_table_id`, `left_columns`, `right_table_id`, `right_columns`, `cardinality` (`many_to_one`/`one_to_one`/`forbidden`), `join_type`, `is_default`, `join_verified` | 明确哪两张表能连、复合关联键、基数及是否禁止裸直连；记录实库探针验证结果 |
| **3. 业务口径与经验** | `semantic_metrics` | `id`, `domain_id`, `name`, `display_name`, `synonyms`, `additivity` (`additive`/`semi_additive`/`non_additive`), `unit`, `status` | 同一个“广告消耗”在不同模块各自独立定义与维护；**对外仅向模型与前端暴露成品指标 `metrics`，隔离半成品原料字段 `measures`** |
| | `semantic_metric_routes` | `id`, `metric_id`, `table_id`, `expression` (完整 SQL 聚合公式), `supported_dimensions`, `required_filters`, `priority`, `is_default` | 同模块多表共存时（如日表 vs 小时表），先校验维度覆盖再选最低扫描成本表 |
| | `semantic_rules` | `id`, `domain_id`, `rule_key`, `name`, `rule_body` (大白话规则), `applies_to_tables`, `applies_to_metrics`, `severity`, `status` | 归因延迟、单位换算、快照表禁忌等业务坑 100% 配置化，不写死进代码 |
| | `semantic_events` | `id`, `domain_id`, `title`, `description`, `start_date`, `end_date`, `source`, `status` | 异动分析时间窗口背景日历（**Phase 1 可选**，后续接自动旁路同步） |
| | `semantic_verified_queries` | `id`, `domain_id`, `question`, `sql`, `referenced_tables`, `referenced_metrics`, `status` | 挂在模块下、经人工审核认证的黄金问答范例 |
| **4. 检索与漂移辅助** | `semantic_embeddings` | `collection`, `domain_id`, `asset_id`, `model_name`, `dimensions`, `source_text`, `embedding` (`halfvec`), `content_hash` | 按 `collection` 隔离对象类型，带 `domain_id` 冗余列实现 Top-K 前硬过滤 |
| | `semantic_value_anchors` | `table_id`, `domain_id`, `column_name`, `raw_value`, `normalized_value`, `display_label`, `frequency` | 高频维度字面量倒排锚点（如 `"WhatsRecovery"` → `project_id = 5`），防向量漏召回 |
| | `semantic_review_snapshots` | `asset_type`, `asset_id`, `snapshot_json` (库/表/列/类型/公式 hash), `incompatible`, `reviewed_by`, `reviewed_at` | **故意不建对物理表/列的外键**，底层删列改类型时保留认证记录并标红告警 |

*(注：第 4 组完全由系统在入库、认证和巡检时自动维护，前端业务用户无感知。)*

---

## 四、在线检索链路与多表关联寻路

### 4.1 三步检索流程（示例走查）

用户提问：**“看看实时看板里，昨天 WhatsRecovery 在美区的买量消耗和 ROAS。”**

1. **第 1 步：先锁定报表模块（划清边界，不串表）**
   - 如果用户已在界面左侧选中「实时看板」频道，或问句里明确提到“实时看板”，直接锁定 `domain_id = realtime`；
   - 如果用户未指定模块（只问“上周美区消耗多少”），且检索同时命中「实时看板」与「经营月报」两个高分冲突模块，系统**直接反问用户确认**，绝不替用户瞎猜。
2. **第 2 步：在模块内部执行三路混合检索（Top-K 前按 `domain_id` 硬过滤）**
   - **`pgvector`（`halfvec`）语义检索**：只在 `domain_id = realtime` 内召回相关指标、规则、黄金 SQL（命中 `广告消耗`、`ROAS`、“`cost_micros` 除以 100 万”规则）。
   - **`pg_trgm` 精确子串检索**：精准命中英文标识符、简称与编码（如 `roas`、`cost_micros`、`UAC_US`）。
   - **进程内轻量中文 BM25 + `semantic_value_anchors` 锚点**：在当前模块候选集内（通常数百条，耗时 `< 2ms`）补齐中文词频权重排序，并精准锚定 `"WhatsRecovery"` → `project_id = 5`、`"美区"` → `country_code = 'US'`。
   - 三路结果经 **RRF（倒数排名融合）** 合并排序。
3. **第 3 步：选表路由 + 有向最短路径 Join 扩展 + 锁定护栏视野**
   - 根据 `semantic_metric_routes` 检查维度覆盖：因问题包含“国家（美区）”，自动选中带国家维度的日表 `ads_google_ads_realtime_daily`，排除无国家维度的小时表。
   - 从 `semantic_joins` 拉取相关合法连接键（如连接 `country_info`、`projects`）。
   - 将最小语义包交给 AI，同时把本轮展示的表与合法 Join 边写入 Layer 2 **`Not-in-View` 白名单**——AI 即使凭记忆写出其他模块的表名，AST 护栏也会直接拦截。

### 4.2 三种多表关联拓扑的处理规则

用户只需登记“两两相邻表”的关联边，系统按三种真实拓扑自动处理 3~4 张及以上多表查询：

| 多表拓扑形状 | 典型示例 | 系统处理规则 |
| :--- | :--- | :--- |
| **星型（一主多维）** | `实时花费表 (N)` + `项目维表 (1)` + `国家维表 (1)` + `渠道字典 (1)` | 每连一张维表行数不会放大，把相关 `N:1` 边一并交给 AI，单条 SQL 连续 `LEFT JOIN` 完全安全 |
| **雪花（多跳链式）** | `订单明细 A → 广告组 B → 广告系列 C → 广告账户 D` | 用户只需登记 `A→B`、`B→C`、`C→D`；系统在 `semantic_joins` 上跑有向最短路径（参考 NVIDIA `find_join_path`），自动补齐中间表 `B`/`C` 与完整复合 `ON` 条件。**铁律：严禁逆向穿过公共维表造假边**（如 `A → projects ← E`） |
| **鸿沟陷阱（多事实表）** | `Google 花费日表 (N)` + `App 订阅收入日表 (N)` 一起算 ROAS | 两张事实表之间不登记直连边（或标 `forbidden`）：<br/>• **同源（都在 Doris）**：各自先在 CTE 里按公共维度（如日期+项目+国家）预聚合到 1:1 再关联，裸直连由 AST 扇出护栏拦截；<br/>• **跨源（Doris + MySQL）**：拆成两条独立远程查询，结果各落不可变 Zstd Parquet（`obj_1`、`obj_2`），再交瞬时内存 DuckDB 本地毫秒级二次 Join（见 [ADR-03](./07-datapilot-architecture-decisions.md)） |

---

## 五、权限与隐私联防（RLS / CLS / PII）

遵循 [ADR-01](./07-datapilot-architecture-decisions.md) 与 [ADR-05](./07-datapilot-architecture-decisions.md)，**语义层只标“数据本身的属性”，RBAC 权限后台只配“人的范围”**，通过三道硬防线联防：

1. **防线 1：采样与检索前隔离**
   - `is_pii = true`（手机号、邮箱、真实姓名、身份证等高敏明文；普通业务主键 `user_id`、`order_id`、`campaign_id` 不算 PII）严禁采样真实值入向量库。
   - 组装 AI 上下文前，直接剥离当前角色无权访问的表和 CLS 禁止列（如“净利润”“毛利率”），让 AI 根本不知道这些列存在。
2. **防线 2：执行前 `sqlglot` AST 硬改写**
   - **CLS / PII 全子句封锁**：禁止列或未授权 PII 列只要出现在 `SELECT`/`WHERE`/`GROUP BY`/`ORDER BY`/`HAVING` 任一位置（防 `WHERE phone LIKE '138%'` 侧信道枚举），直接拦截报错。
   - **RLS 子查询包裹替换**：把 SQL 中每处受控物理 `exp.Table` 整节点替换为纯净的安全内联子查询，彻底免疫 `OR 1=1`、`CTE`、`UNION ALL` 与 `LEFT JOIN` 穿透：

```sql
-- AI 生成的原始 SQL
SELECT country_code, SUM(cost)
FROM ads_daily
WHERE stat_date = '2026-12-20'
GROUP BY country_code;

-- 护栏自动改写后实际发往数仓的 SQL（仅保留 CLS 允许列 + 焊死 RLS 行条件）
SELECT country_code, SUM(cost)
FROM (
  SELECT stat_date, country_code, cost
  FROM ads_daily
  WHERE country_code = 'US' AND project_id IN (5, 9)
) AS ads_daily
WHERE stat_date = '2026-12-20'
GROUP BY country_code;
```

3. **防线 3：返回脱敏与缓存隔离**
   - 特许角色可见的敏感字段在返回前端前统一掩码（明文绝不进入模型上下文）。
   - SQL 缓存只存 SQL 不存结果，缓存 Key 强制绑定 `rls_policy_hash + semantic_version`，且命中缓存后必须重新通过 AST 护栏。

---

## 六、AI 可见内容 vs 用户可见输出（后厨与前厅隔离）

| 维度 | “后厨”（AI 内部执行可见） | “前厅”（业务用户最终可见） |
| :--- | :--- | :--- |
| **表名与字段名** | 本模块被召回的物理表名、允许列名、类型、主键/分区键、枚举样例（**禁见**：其他模块表、无权表、PII/禁止列明文与采样） | **100% 隐藏物理表名和英文字段名**。结果表格表头、ECharts 图表坐标轴和图例，由后端根据 `semantic_columns.display_name` 和指标中文名**确定性翻译成业务词**（如 `stat_date` → `统计日期`，`cost_usd` → `广告消耗(美元)`） |
| **公式与口径** | 完整 SQL 表达式（如 `SUM(cost_micros)/1000000.0`）、必带过滤条件、`JOIN ON` 条件 | 仅用**业务大白话**说明口径（如“口径：实时投放原币口径，已折算为美元；说明：近 7 天归因尚未完全成熟”），严禁在正文吐出 `cost_micros`、`ad_group_id` 等代码词 |
| **技术溯源** | 完整执行 SQL、扫描分区、Parquet 数据对象血缘 | **默认折叠隐藏**：提供两个轻入口——① 面向业务用户的「口径说明」小标签（展示模块名、指标中文定义、筛选条件）；② 按角色可见的「查看底层 SQL」折叠抽屉，供分析师/数仓排查审计 |
| **准确性门禁** | 输出前强制执行 0-Token 数字溯源核查（~10ms） | 确保报告正文里的所有关键数字与真实查询结果集及派生集合 100% 一致 |

---

## 七、参考方案剖析：纯编译型语义层（“大模型点菜 + 编译器出 SQL”）的优缺点与借鉴取舍

除四大项目源码外，行业中另一类典型路线是**纯编译型语义层**（如自研轻量版 dbt MetricFlow / Cube）：不让大模型直接写 SQL，而是要求大模型只输出“指标 + 维度 + 时间 + 过滤”结构化 JSON，由确定性编译器统一生成 SQL（包括窗口、占比、移动平均、累计、跨模型比率子查询、默认过滤与行权限注入）。

### 7.1 优缺点客观对比

| 维度 | 核心优点 | 核心缺点与隐含局限 |
| :--- | :--- | :--- |
| **准确性与安全性** | 常规标准报表取数 **100% 确定性**，彻底消除大模型 SQL 语法幻觉；派生表达式白名单禁止子查询与裸列引用，从语法上收缩注入面 | 强依赖前置规范的总线矩阵、标准词根表与干净的 ADS/DWS 单表宽表；遇到**跨 Doris + MySQL 拼表**、**倒三角留存宽表**等异构结构时难以强行套用 |
| **工程成本与维护** | 编译期统一注入默认过滤与行权限；发布前通过静态体检（引用完整性、同义词冲突、表达式语法、权限完整性）把错误拦在入库前 | **自研全能 SQL 编译器工程成本极高**：覆盖聚合/派生/占比/同比环比窗口/跨模型比率子查询且同时兼容 Doris 与 MySQL 双方言，本质等同从零重写一套 MetricFlow/Cube，违背最小必要代码原则 |
| **分析灵活性与评测** | 配套**离线规划模拟 + 在线真库双回归**，迭代反馈快；基础洞察数字由确定性节点在查询结果上算出，不让大模型心算 | 只适合固定 BI 查数；面对“先看大盘、再按国家下钻、再查异常广告组明细”的多跳开放式归因分析，一旦超出预建模型范围即哑火 |

### 7.2 DataPilot 的吸收清单与两期演进策略

- **立刻吸收进模型与治理（高收益、低成本）**：
  1. **`grain` 业务粒度说明**（有真实复合主键由机器自动翻译生成草稿，特殊表由人工补全，详见 Q8）；
  2. **区分原料 `measures` 与成品 `metrics`**，对外仅向模型和业务端暴露成品指标，砍掉半成品字段乱算；
  3. **指标分类显式建模**（尤其明确“跨模型比率”须各自先聚合再相除，与防扇出规则天然对齐）；
  4. **发布前 4 项静态体检（Linter）**：引用完整性、**同义词冲突检测**、表达式语法白名单校验、权限声明完整性；
  5. **离线快速回归 + 在线真库回归双评测**，加速语义层迭代验证；
  6. **先单域闭环再扩域**（先拿「实时看板」跑通全链路），基础涨跌幅/占比等洞察数字由确定性代码计算后再交模型写文案。
- **SQL 生成务实分期（避免过度工程）**：
  - **Phase 1**：坚持 **“强语义契约（模块隔离 + 合法 Join + 成品指标公式）+ AI 写 SQL + `sqlglot` AST 硬护栏”**，最快跑通单域可信问数与多跳归因闭环；
  - **Phase 2（按需双轨叠加）**：因为底层表结构已具备清晰的 `domain`、`grain`、`dimensions`、`metrics`、`default_filters`，未来若发现 70% 高频查询集中在固定单表标准问数，随时可以在同一套语义模型上叠加一个轻量单表确定性查询生成器（双轨并存：标准查数走编译、复杂下钻走 AI + 护栏），无需推倒重来。

---

## 八、核心设计 Q&A

### Q1：「维护发版/涨价事件日历」是干嘛的？一定要有吗？

- **用例子讲清楚**：老板问“为什么 12 月 10 号美区 ROAS 突然跌了 25%？”，数仓里只有消耗和收入数字，没记“12 月 10 号 App 发新版把订阅从 \$4.99 涨到 \$6.99”。没有事件日历，AI 只能干巴巴复述“付费率降了”甚至瞎猜；有了它，查 12 月 8~14 日数据时会自动带出该事件，AI 就会客观标注“下跌时间与美区涨价重合（标为待核实线索）”。
- **取舍结论**：它**只在“异动原因分析”时有用**，对日常查数无用；若全靠人工录入很容易沦为空表。**第一期语义层可设为可选（不作为必填项）**，后续进入深度异动分析阶段再接极简自动化旁路（发版群 Webhook、公共节假日、广告变更日志表）自动同步。

### Q2：汇总方式三选一（可直接累加 / 不能按天相加 / 比率不可直接求平均），能包含所有指标吗？

- **结论**：覆盖 **95%+ 常规商业指标的防错需求**，但必须区分**「护栏防呆分类」**与**「完整计算公式」**两件事。
  - `additive`（完全可加）：花费、收入、曝光、点击、订单数，全维度可直接 `SUM`。
  - `semi_additive`（半可加）：期末在订会员数、账户余额、库存，同天可按国家 `SUM`，**严禁沿时间列 `SUM`**。
  - `non_additive`（不可加兜底桶）：囊括**比率/均值**（ROAS、CTR、留存率、ARPU）、**去重数**（7 日 UV、去重付费人数）、**分位/极值**（P95 耗时、中位数、最大单笔）——它们都**不能**对预计算结果列直接 `SUM` 或 `AVG`，必须按指标自带的完整 SQL 聚合公式重算（例如 `SUM(rev)/NULLIF(SUM(cost),0)`、`COUNT(DISTINCT user_id)` / Doris `BITMAP_UNION_COUNT`、`PERCENTILE(x, 0.95)`）。
- **前端建议**：做成 4 个大白话选项——`可直接累加` / `不可跨天累加（余额/在订数）` / `比率类（分子分母重算）` / `去重或分位等特殊聚合`，业务人员一眼能懂。

### Q3：为什么用 `pg_trgm` 而不用 BM25？BM25 不是刚好和 `pgvector` 组混合检索吗？

- **`pg_trgm`**（PG 自带）：擅长**英文缩写、精确子串、表名字段名**（搜 `cost_micros`、`UAC_US`、`roas` 走 GIN 索引极快），但不懂词频权重（TF-IDF），且按 3 字切片导致对 **2 字中文词**（如“消耗”“留存”“美区”）支持较弱。
- **PG 插件 BM25**（如 ParadeDB `pg_search`）：能力强，但标准 `pgvector/pgvector:pg17` 镜像未内置，需换定制镜像，且多数云厂商托管 RDS 不允许装第三方 Rust 插件。
- **推荐折中方案（兼容标准镜像与云 RDS）**：**标准 PG `pgvector`（语义向量）+ `pg_trgm`（英文/编码精确匹配）+ Python 进程内轻量中文 BM25（仅对当前模块数百条候选做分词打分，耗时 `< 2ms`）**，三路做 RRF 融合。若确定只用自建 Docker PG 且不迁云 RDS，也可直接切 ParadeDB 镜像。

### Q4：为什么阿里（QwenPaw-Data 2.0）要用图数据库（Neo4j / Hologres AGE）来存储？

1. **装的是“四张异构大图”而非单纯数仓语义**：在它的源码 [`graph.py`](https://github.com/agentscope-ai/QwenPaw-Data/blob/main/packages/qwenpaw-data-context/src/context_manager/schema/graph.py) 里，除了数仓的 `Domain`/`Dataset`/`Metric`/`Table`，还塞进了从文档抽出来的大量 `Entity`（实体）、`Event`（事件）及其层级/影响边，以及海量聊天 `UserMemory`，需要支持 2~4 跳开放漫游。
2. **直接把原生 Cypher 暴露给 Agent**：让模型调 `query_graph` 自由探图。
3. **代价沉重**：源码显示它后台增删改查依然用 12 张 SQL 关系表（`semantic_config/tables.py`），再额外写一套庞大的“编织任务（`weave_assembler`）+ 心跳租约 + 事务失败回滚栈（`RecoveryStackHead` / `UndoBatch`）”同步到图库。
- **DataPilot 结论**：我们聚焦结构规整的数仓语义（模块 → 表 → 列、表 ↔ Join ↔ 表、指标 → 路径 → 表），用单库 PG 关系表存节点和边，表间寻路在内存跑 `< 0.1ms`，直接省掉图库运维和双写回滚的巨大负担。

### Q5：RLS、CLS 和 PII 怎么解决？

- **大白话定义**：RLS（行级权限，如美区运营只能看 `country_code = 'US'`）；CLS（列级权限，如普通运营禁看净利润/毛利率）；PII（个人高敏明文，如手机号、邮箱、真实姓名；普通业务主键 `user_id`/`order_id` 不算 PII）。
- **解决方式**：语义层标数据属性、RBAC 权限后台配角色范围，通过**三段硬防线**落地：① 采样与检索前剥离无权表/列及 PII 样本；② 执行前 `sqlglot` AST 全子句封锁 CLS/PII + **RLS 子查询包裹改写**（完整 SQL 见第五章）；③ 返回前脱敏掩码 + 缓存 Key 绑定 `rls_policy_hash` 且命中必重过护栏。

### Q6：只登记两两表的关联，遇到 3~4 张甚至更多表关联怎么办？

- 像高德导航一样：修路只登记“相邻两个城市之间的路”（两两表关联边），真要跨三四个城市由系统自动拼路线。
- 按三种拓扑分别处置（详见 4.2 节）：**星型**（一主多维直接连）、**雪花**（有向最短路径自动补中间表与复合 `ON`，严禁逆向穿过公共维表造假边）、**鸿沟陷阱**（多事实表同源强制 CTE 预聚合、跨源分别查落 Parquet 后交瞬时内存 DuckDB 二次 Join）。无合法路径且无公共汇总维度时直接诚实拒答。

### Q7：RLS 子查询包裹替换会影响查询性能吗？

- **核心结论**：在 **Apache Doris（Nereids 优化器）** 和 **MySQL 8.0+（默认开启 `derived_merge=on`）** 下，**95% 的常规查询几乎零额外性能损耗，甚至会因为提前过滤掉无权行而更快**。
- **底层原因（大白话）**：这种最简单的“视图式子查询”在数据库优化器眼里只是一层透明包装纸。真正执行前，优化器会自动做**视图合并（Derived Table Merge）和谓词下推（Predicate Pushdown）**——把外层的分区条件（如 `stat_date = '2026-12-20'`）、索引条件、内层的 RLS 条件（如 `country_code = 'US'`）合并到一起直接压到最底层的表扫描上，**并不会傻乎乎先把整张大表查出来放进临时表再过滤**。
- **顺带解决一个隐蔽的算错坑（`LEFT JOIN` 正确性）**：
  - 如果把右表的 RLS 条件直接拼到外层 `WHERE`，会把 `LEFT JOIN` **静默退化成 `INNER JOIN`**，导致没匹配上右表的左表行全部丢掉、汇总数算小；
  - 用子查询把右表包裹起来，RLS 条件会在连接**前**作用在右表上，既防穿透又完美保留 `LEFT JOIN` 的业务语义。
- **真正会导致性能退化的 3 个坑与规避铁律**：
  1. **严禁往内层子查询塞“阻断合并”的语法**：绝对不能加 `DISTINCT`、`GROUP BY`、`LIMIT`、`UNION`、`OFFSET` 或物化提示（否则会迫使数据库把子查询落成临时表，外层分区键下推失败）。护栏生成的子查询必须是最纯净的：`SELECT <allowed_cols> FROM tbl WHERE <rls_cond>`。
  2. **RLS 条件本身必须是“裸列好条件”**：权限后台配置的过滤条件应使用裸列等值 / `IN`（如 `country_code = 'US'`、`project_id IN (5, 9)`），严禁在列上套函数（如 `LOWER(country_code) = 'us'`）破坏索引和前缀键裁剪。
  3. **执行前原生 `EXPLAIN` 成本兜底**：改写完成后，由 `WarehouseAdapter.check_cost(rewritten_sql)` 跑一次原生 `EXPLAIN`（Doris 核对 `partitions=hit/total` 是否真正命中分区裁剪，MySQL 核对是否退化为全表扫），一旦发现优化器未按预期下推，直接拦截而不是放进生产数仓硬跑。

### Q8：表已经有了唯一键（`primary_key`），为什么还要单独维护 `grain`（一行代表什么）？

- **先说实话**：对于拥有清晰复合主键的干净 DWS 宽表（例如 `stat_date + project_id + ad_group_id + country_criterion_id + ad_network_type`），**看唯一键确实就能看出大半粒度**，完全没必要强迫所有人给每张表再重复手写一遍。
- **但仅靠唯一键会在 3 类真实数仓场景下失效**：
  1. **自增代理主键（`id`）**：MySQL 业务表极常见，光看 `PRIMARY KEY (id)` 完全看不出一行代表“一个订单”“一条订单明细”还是“一条日汇总”；
  2. **相同主键、不同业务口径或状态形态**：同样以 `(stat_date, project_id, ad_group_id)` 为主键，表 A 可能是“当日曝光点击流水”，表 B 可能是“当日新用户队列 D0~D7 累计转化宽表”；同样以 `(user_id)` 为主键，表到底是“当前最新状态快照”还是“注册首日表现汇总”，光看主键列名完全分辨不出来；
  3. **Doris `DUPLICATE KEY`（明细模型）不是唯一键**：它只是排序键，允许同一组键出现多行重复数据（如某用户一天多条行为事件），如果 AI 把它当成唯一键去连表或去重汇总，数字会直接算错。
- **零负担落地策略**：不需要人工逐表手填——接入表时，**有真实复合主键的干净表由系统自动把主键列翻译成 `grain` 草稿**（如“每天 × 每个项目 × 每个广告组 × 每个国家 × 每个广告网络”），仅对代理主键表、快照表、队列宽表和 `DUPLICATE KEY` 明细表要求人工补一句大白话业务说明。
