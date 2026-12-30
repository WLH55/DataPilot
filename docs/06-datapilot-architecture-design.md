# DataPilot 企业级 Data Agent 整体架构设计文档（v2.0）

> **文档状态**：整体架构定稿（v2.0，已吸收深度调研、多轮第一性原理架构对齐及独立同行评审修正）  
> **前置调研基线**：[01-cappy](./references/01-cappy-deep-research.md) · [02-agentic-bi](./references/02-agentic-bi-deep-research.md) · [03-qwenpaw-2.0](./references/03-qwenpaw-data-2.0-deep-research.md) · [04-nvidia-auto-ontology](./references/04-nvidia-auto-ontology-deep-research.md) · [05-对比问答](./references/05-data-agent-comparison-and-qa.md) · [小红书](./references/小红书数据开发AI化实践-借助知识工程与本体语义层让AI读懂数据开发.md) · [高德上](./references/高德Data_Agent实践-从业务问题到可信数据（上篇）.md) / [高德下](./references/高德Data_Agent实践-从数字到业务决策（下篇）.md)  
> **适用范围**：面向 **Google 投放广告 + App 会员订阅 + 常规互联网产品分析** 场景，对接专职数仓团队维护的 **Apache Doris + MySQL** 只读数仓，提供「自然语言问数 → 自动取数分析 → 可视化交互报告（可维护专业图表模板 Skill + 用户 0ms 合法切换图表）」。

---

## 一、设计总纲：五大架构铁律与行业实践融合

从第一性原理出发，DataPilot 整套架构收敛为五条不可动摇的工程铁律：

1. **核心循环极简且 100% 业务无关**：`Core Agent Loop` 是纯粹的操作系统级内核（受控 ReAct 闭环 + 断点续传 + 硬刹车 + 上下文预算），**严禁把任何业务规则（如归因延迟天数、时区、多币种、特定表口径）写死进内核代码**；业务事实全进**语义层**，专业套路与图表模板全进**技能库（Skills）**，底层能力收敛为 **7~8 个固定原子工具（Tools）**。
2. **放行路径确定性化，诚实拒答高于一切**：只读拦截、子查询包裹 RLS、表/列白名单、顶层裸列分区裁剪、三态可加性/防扇出、以及全量覆盖快慢路径的 **0-Token 数字溯源核查** 全部由代码硬卡；查无此数或连续校验不过时明确拒答，绝不编造数字。
3. **计算瞬时化、状态外置化、渲染解耦化**：远程数仓负责大表分区粗筛，中间结果以不可变 Zstd Parquet 外置落盘（本地目录或已有 PG，零新增对象存储）；`run_duckdb_sql` 每次现拉现毁 `:memory:` 实例加载所需 Parquet 完成跨源二次计算；90% 查询不启动容器沙箱，复杂统计由 AI 按需调用无网容器沙箱；前端统一由 Apache ECharts 按纯数据 `ChartSpec` 渲染，实现常规图表 0ms 秒切。
4. **单主大脑统筹，拒绝多角色群聊**：由唯一 `Core Orchestrator` 统筹全局意图、记忆、血缘与叙事，仅在「隔离视角防盲区（`Self-Judge`）」「隔离检索噪音（`Explore`）」「多板块并发提速（`Parallel Worker`）」三类有硬收益场景下按需派生无状态受控子体。
5. **双时间尺度与极简运维底座**：会话内单次纠偏绝不自动污染全局规则；系统底座坚持**单库轻量 PostgreSQL 一库多用 + 标准 OpenTelemetry 可观测接口**，拒绝提前引入 Neo4j、Milvus、MinIO、ClickHouse 等重型运维组件。

### 六大行业实践融合与取舍矩阵

| 行业来源 | DataPilot 吸收的核心机制 | 明确舍弃的过度设计 |
| :--- | :--- | :--- |
| **Cappy 26.4.0** | 瞬时 `:memory:` DuckDB 二次 Join + 结果持久化重建、工具双份输出（40 行给模型/全量给前端）、动态工具裁剪 `PromptComposer`、5 类外置硬刹车、悬挂工具终态归一 | 放弃仅靠正则做 SQL 校验；放弃绑定不支持 Doris 的 MetricFlow |
| **Agentic BI** | 语义与执行双平面解耦、`sqlglot` 确定性硬护栏、局部回退重试（≤3）、`Fail-Closed` 诚实拒答 | 放弃“一问一 SQL”的刚性单向管道（阻碍多步归因）与纯手工重手写 YAML |
| **QwenPaw-Data 2.0** | 双时间尺度隔离、企业口径与部门偏好作用域分离、`Skill-Hub` 事实与方法解耦、`Data-Native` 数据对象血缘、独立上下文 `Self-Judge`、Eval 防泄漏隔离 | 放弃重型独立四图 Cypher 图数据库与全自动无人审批改库 |
| **NVIDIA Auto-Ontology** | `check_answerable` 可回答性预检 + 字面量倒排锚点、零前置 Schema + `Not-in-View`、空结果三级探针 + 反 `SELECT NULL`、**0-Token `answer_numbers` 数字溯源**、无外键漂移快照、`fixed/broke` 翻转账本 | 放弃重型 8B Reranker；补齐其缺失的动态 RLS、DuckDB 二次计算、分析/图表 Skill 与容器沙箱 |
| **小红书 (OLA/DWA)** | 三层知识建模（本体/指标语义/物理映射）、单指标多路径 `routes[]` 严格多选一选表、真实需求评测集 | 放弃存量 ETL 逻辑血缘反推引擎（DataPilot 专注只读分析，不负责数仓 ETL 开发）及 Phase 1 定时跨层数值对账（属数仓自身 DQC 职责，后续按需再议） |
| **高德 (上/下篇)** | 「降维取可信数 + 升维出业务判断」全链路、CFHL 框架、可得性核对、轻量事件自动采集旁路、先做减法再配参照、AI 提供带置信度的 A/B 可选项而非替人拍板 | 避免对简单即时查数强行跑全量重校验导致耗时飙升 |

---

## 二、全景七层架构与极简基础设施拓扑

系统基础设施严格收拢为 **1 个轻量 PostgreSQL 17（一库多用）+ 本地/已有共享 Parquet 存储 + 按需容器沙箱 + 统一模型网关**，可观测层面向 **标准 OpenTelemetry (OTel) 接口** 编程（默认复用 PG + Prometheus，零额外重型中间件，随时可零代码切接 Langfuse/Tempo）。

```mermaid
flowchart TB
    subgraph L7["Layer 7: 用户交互与全渠道接入层"]
        WEB["Web 双栏工作台 (左侧对话 + 右侧交互报告画布 + 0ms 合法切图)"]
        ADMIN["Web 治理后台 (数据源配置 / 语义认证 / 事件 / Skill / 权限)"]
        IM["IM 办公入口 (钉钉/飞书/企微 轻问数与卡片跳转)"]
        MCP["只读 MCP Server (无状态 OAuth 验权供外部 Agent 复用)"]
    end

    subgraph L3["Layer 3: Agent 核心层 (单主大脑 + 零业务逻辑内核)"]
        PRE["Pre-Hook: 身份权限 + check_answerable 预检 + HarnessPolicy (Fast / Deep)"]
        LOOP["Core Agent Loop (极简自研异步循环 + 透明 PG 状态表 + 悬挂归一 + 硬刹车)"]
        TOOLS["固定原子工具集 (7-8 个通用能力)"]
        SKILLS["热插拔 Skills (纯数据图表模板 Skill + 分析方法 SOP)"]
        MEM["显式可控三层记忆 (血缘工作记忆 + 确认制偏好 + 分类失效)"]
        SUB["按需受控子体 (独立 Self-Judge / Explore / 并行 Worker)"]
        BOX["按需预热无网络容器沙箱池 (仅复杂统计时由 AI 触发)"]
    end

    subgraph L1["Layer 1: 语义与本体层"]
        DRAFT["轻量起草与巡检器 (读建表主键/水位线/结构漂移/发布冒烟)"]
        EVT["轻量只读事件同步旁路 (发版 Webhook / 变更日志 / 节假日 / 人工)"]
        SEM["三层作用域资产 (企业本体与通用规则 / 多路径三态指标 / 部门偏好)"]
        PG[("PostgreSQL 17 (单库多用: 业务库/Checkpointer/OTel Trace与审计/pgvector(halfvec))")]
    end

    subgraph L2["Layer 2: 数据执行与安全护栏层"]
        GUARD["90% 通用 sqlglot AST 硬护栏 (只读 / 子查询包裹 RLS / 顶层分区 / 三态与扇出)"]
        ADAPTER["可插拔只读 WarehouseAdapter (Doris/MySQL + 10% 引擎成本预检与超时)"]
        STORE[("不可变 Zstd Parquet 存储 (单机本地挂载目录 / 多机已有PG或共享盘)")]
        DUCK["无状态瞬时 DuckDB (:memory: 现拉现毁，加载 Parquet 视图做二次 Join)"]
        POST["后置门禁 (双份输出 40行/全量 + PII 掩码 + 空结果探针 + 0-Token 数字溯源)"]
    end

    subgraph L456["Layer 4 / 5 / 6: 可观测 · 评估 · 受控迭代闭环"]
        OBS["Layer 4: 标准 OpenTelemetry 接口 (默认 PG Trace/审计 + Prometheus，可插拔 Langfuse)"]
        EVAL["Layer 5: 三层黄金评测集 (dev与heldout严格隔离 / fixed-broke账本 / 安全红队)"]
        EVO["Layer 6: 离线摩擦聚类 -> 候选提案 -> Owner 审批 + 回归门禁 -> 版本发布与回滚"]
    end

    subgraph INFRA["外部基础设施"]
        LLM["统一 OpenAI 兼容模型网关 (Reasoning / Fast / Embed / Judge 四角色路由)"]
        DW[("企业只读数仓: Apache Doris (独立 Workload Group) + MySQL 只读从库")]
    end

    WEB & IM & MCP --> PRE --> LOOP
    ADMIN --> SEM --> PG
    DRAFT & EVT --> PG
    DRAFT -. "只读元数据与探查" .-> DW
    LOOP <--> PG
    LOOP <--> LLM
    LOOP --> TOOLS
    TOOLS --> SEM & SKILLS & MEM
    TOOLS --> GUARD --> ADAPTER --> DW
    ADAPTER --> POST --> STORE
    DUCK <--> STORE
    TOOLS --> DUCK
    TOOLS -. "仅复杂统计按需触发" .-> BOX
    BOX -. "只读挂载" .-> STORE
    LOOP --> SUB --> LLM
    LOOP -. "OTel 统一埋点" .-> OBS
    OBS --> EVO --> EVAL
    EVAL -. "回归通过并审批后发布" .-> SEM & SKILLS
```

---

## 三、七大架构层级详细设计

### Layer 1：语义与本体层（配置驱动的“活业务说明书”）

解决“AI 看不懂物理缩写、算错业务口径、选错明细/汇总表、混用部门习惯”的核心痛点，**坚持配置驱动、绝不把业务细则写死进代码**。

1. **三层作用域建模（企业共享 vs 部门隔离）**
   - **企业本体层（Ontology）**：核心业务实体（广告系列、素材、App、订阅订单、用户）、业务黑话与同义词（“买量回本 = ROAS”、“美区 = US”）、枚举值映射、**通用自然语言业务规则与排坑说明（`business_rules` / `usage_notes`）**（所有垂直业务注意点——如 Google D7 归因 7 天成熟延迟、MySQL 当前状态表禁查历史趋势、跨源时区对齐、多币种须用 `amount_usd`——全部以可读规则维护在此，按需召回给 AI 阅读，内核零硬编码），以及带 `[start_date, end_date]` 生效期的**业务事件日历**。
   - **企业指标与多路径语义层（Metrics & `routes[]`）**：
     - 唯一认证公式、必带过滤条件（如 `is_sandbox = 0`）、高敏列 `is_pii: true` 标记、以及 **三态可加性声明**：
       - `additive`（花费、收入：全维度可 `SUM`）
       - `semi_additive`（如期末在订会员数、DAU：空间维度可 `SUM`，**严禁沿时间列 `dt` 求和**）
       - `non_additive`（ROAS、CTR、留存率、去重 UV：**禁直接 `SUM`/`AVG`**，须分子分母分别聚合或使用 Doris `BITMAP_UNION_COUNT` 等底层汇总表达式）
     - **多路径选表 `routes[]`（借鉴小红书）**：同一指标在 Doris DWD 明细表与 DWS 日汇总表共存时，声明各路径支持的维度与单日量级，选路时将各路线连同支持维度与快慢说明一并交由 AI 自选，护栏仅校验所选表属于 `routes[]`（详见 [10 号文档 Q18/Q23](./10-semantic-layer-design-draft-and-qa.md)）。
   - **部门与个人作用域层（Workspace Scope）**：隔离投放组、产品组、管理层的默认拆解维度与常用看数视角，严禁覆盖企业统一指标公式。
2. **轻量起草、模块级版本发布与漂移守护**（细化定稿见 [10-semantic-layer-design-draft-and-qa.md](./10-semantic-layer-design-draft-and-qa.md)）
   - **轻量元数据起草器（不引入重型 8B Reranker）**：面向专职数仓维护的干净分层表（`dwd_`/`dws_`/`dm_` 白名单），**直接解析 Doris `SHOW CREATE TABLE`（`UNIQUE KEY`/`AGGREGATE KEY`/`BITMAP`/`HLL`）与 MySQL 主键作为真实复合主键**，并轻量探测表级**最新完整数据日期（水位线）**；**不做**动态业务实体名（项目/设计师等）全量搬运抽样（改由强 AI 按需实时只读查库）。
   - **模块级不可变发布包（Tag 模式）与三合一结构漂移守护**：Owner 在 Web 治理台审核发布时，对新增/改动指标跑**最新 1 天分区实库冒烟预览**防公式手滑，打包生成模块级不可变只读快照（`v1/v2/v3`）并切换生效指针（支持 0 秒回滚与导出 YAML）；线上运行定时元数据指纹 + 手动同步 + 在线 `Unknown column` 即时单表复核监测改表漂移并列级精准标红 `incompatible`（跨层 DWD/DWS 数值对账属数仓 DQC 职责，Phase 1 不提前建设）。
   - **轻量只读事件自动采集旁路（借鉴高德下篇）**：除人工录入外，通过极简只读 Webhook/同步脚本对接发版通知、Google Ads 变更日志表、公共节假日 API 及 IM `/event` 快捷录入，防止事件日历两周后沦为僵尸空表。
3. **自适应混合检索索引（单库 PostgreSQL，零 `pg_trgm`）**
   - 依托 PG `pgvector`（`halfvec` 向量）+ **进程内轻量中英文 `BM25`** 双路 RRF 融合 + 轻量关系边表（按命中表双向扩跳输出局部路网交由 AI 选路）+ **极简编码翻译与俗称字典**（不含动态业务实体名），按模块规模自适应披露（小模块附全量精简目录，大模块 Top-K + AI 翻书补搜）。

---

### Layer 2：数据执行与安全护栏层（可信取数、权限防线与无状态二次计算）

1. **两层账号解耦与可插拔只读数仓适配器（`WarehouseAdapter`）**
   - **两层账号模型**：管理员在 Web 后台「数据源配置」中填入 DBA 分配的只读服务账号（可全局 1 个，或按业务域分库配多个只读账号）；应用层员工用企业 SSO/IM 登录并绑定角色与权限范围。所有用户查询经护栏完成权限改写后，经对应只读服务账号执行。
   - **统一引擎接口**：首批实现 `DorisAdapter`（绑定独立 `Workload Group` 资源隔离防打死公司看板，拉黑外部 `mysql_catalog.*` 联邦库防穿透在线交易库，建连强制 `SET query_timeout` 与 `exec_mem_limit`）与 `MySQLAdapter`（连只读从库，设 `max_execution_time`），预留统一接口随时扩展其他数仓。
2. **计算瞬时化 + 状态外置 Parquet + 无状态 `:memory:` DuckDB**
   - **状态外置（彻底解决多 Worker 断点续传与 OOM）**：每次远程 SQL 或二次计算产出的全量结果，**立即写入不可变 Zstd Parquet**（单机部署存本地挂载目录 `/data/query_results/`，多机集群存已有 PG 或公司共享盘，**零新增 MinIO/OSS**）。PG Checkpoint State 只存轻量 `DataObjectMeta`（`obj_id`、上游血缘、过滤签名、Parquet URI、Schema、行数）。
   - **瞬时无状态 DuckDB**：`run_duckdb_sql` 不常驻内存连接——每次调用现拉全新 `:memory:` 实例（限制 `memory_limit`、`enable_external_access=false` 仅白名单放行本次所需 Parquet），将 SQL 引用的 `obj_1` 动态注册为 `CREATE TEMP VIEW obj_1 AS SELECT * FROM read_parquet(...)`，毫秒级完成跨 Doris/MySQL 二次 Join、双事实表分开聚合关联或与上传 CSV 拼表，在 `finally` 中立即销毁。
   - **工具双份输出（Dual Output）**：仅向 LLM 返回截断后的前 **40 行**（单格 ≤ 200 字符）+ 总行数与统计摘要；全量 Parquet 供前端图表渲染、DuckDB 二次计算与沙箱只读读取。
3. **90% 通用 `sqlglot` AST 硬护栏 + 10% `Adapter` 引擎成本预检**
   所有发往数仓的 SQL 必须串行通过（Phase 1 不做 SQL 缓存，理由见 [10 号文档 Q23](./10-semantic-layer-design-draft-and-qa.md)）：
   - **① 语法与只读闸（通用）**：`sqlglot.parse_one(sql, read=adapter.dialect)` 解析完整 AST，严禁多语句、任何 DDL/DML 写操作及危险系统函数。
   - **② 视野门禁、列封锁与「子查询包裹式」RLS 改写闸（通用）**：
     - 校验目标表必已被本轮检索展示（`Not-in-View` 防盲猜表），核对用户角色的表/列白名单；
     - 禁止访问列与 `is_pii: true` 高敏列在 **执行前** 严禁出现在 `SELECT/WHERE/GROUP BY/ORDER BY/HAVING` 任何位置（防侧信道枚举）；
     - 通过 `sqlglot.optimizer.scope.traverse_scope` 将 SQL 中每一处物理 `exp.Table` 整节点替换为内联安全子查询 `(SELECT <允许列> FROM db.tbl WHERE <RLS条件>) AS alias`，从根源上 100% 免疫 `OR`、`CTE`、`UNION ALL`、`LEFT JOIN` 权限绕过。
   - **③ 顶层合取分区裁剪闸（通用）**：配置了分区键（如 `dt`）的大表，要求分区条件必须位于 `WHERE` 顶层 `AND` 合取链且为裸列比较（严禁 `DATE_FORMAT(dt)` 套函数或混入 `OR` 分支）并受最大日期跨度约束。
   - **④ 三态可加性与防扇出闸（通用）**：拦截非可加比率误用 `AVG()`、拦截半可加指标沿时间列 `SUM()`、检查认证指标必带过滤条件；基于引擎真实复合主键元数据与 Chasm Trap 规则，拦截单 `SELECT` 直连 $\ge 2$ 张事实表未各自先 CTE 预聚合的扇出翻倍。
   - **⑤ 引擎专属物理成本预检闸（10%，封装在 `adapter.check_cost(sql)`）**：通用护栏不写引擎判断分支，统一调用适配器——`DorisAdapter` 解析原生 `EXPLAIN` 核对命中分区数（`partitions=hit/total`）并一票否决无条件 `NESTED LOOP JOIN`；`MySQLAdapter` 解析 `EXPLAIN FORMAT=JSON` 拦截全表扫。
4. **务实两档隐私 + 后置体检 + 全量 0-Token 数字溯源 + Fail-Closed**
   - **务实两档隐私（不做过度哈希假名化）**：普通内部业务 ID（`user_id`、`order_id`、`campaign_id`）正常查询连表；仅真正的高敏明文列（手机号、邮箱、真实姓名等）标 `is_pii: true` 禁止进入模型上下文或展示前掩码。
   - **后置轻量体检**：0 行结果自动触发**三级单条件谓词探针**（定位哪个字面量大小写/格式失配，并反制模型提交 `SELECT NULL` 作弊）；核查比率区间、除零与数量级异常。
   - **全量 0-Token `answer_numbers` 数字溯源门禁（覆盖 Fast 与 Deep 双路径！）**：借鉴 NVIDIA，在交付给用户前用确定性代码（~10ms、0 Token）比对正文所有关键数值与 `DataObject` 原始单元格及跨行跨列派生集合，发现数字幻觉立即打回修正 1 次，仍不符则确定性降级吐出精确格式化数据摘要。
   - **失败三档处置**：并发/限流指数退避重试；护栏打回仅局部重写 SQL（上限 3 次）；缺数据或 3 次不过直接 **`Fail-Closed` 诚实拒答**。

---

### Layer 3：Agent 核心层（单主大脑 + 极简业务无关内核 + 图表 Skill）

1. **Agent 拓扑定位：单主大脑统筹 + 3 类按需隔离专用子体**
   - 坚决弃用拟人化多角色 Agent 串行传话（防失真、可靠性连乘衰减与延迟翻倍），由唯一 **`Core Orchestrator`（主大脑）** 统筹全局。
   - 严格按「隔离上下文防盲区/防噪音」或「并发提速」第一性原理，仅按需派生 3 类无状态受控子体：
     - **① 独立裁判 `Self-Judge`**：仅深度报告交付前（Post-Hook）在独立上下文运行，不读主大脑思维链，核查统计逻辑（如重叠人群均值不可相加）与因果证据链（缺底层对照强制降级标注为“待核实线索”）。
     - **② 只读探索 `Explore`**：仅在大规模表空间/多文档模糊排查时按需拉起，仅返回精炼表清单与口径摘要。
     - **③ 并行下钻 `Parallel Worker`**：仅在多板块专题长报告时按大纲并发分析；严格使用隔离命名空间（`w{idx}_obj_{n}`）、共享全局 `RunBudget` 费用上限与 Doris 并发信号量（≤3），仅回传压缩结构化章节对象（`SectionArtifact`）。
2. **六大经典 Agent 设计模式组合（以受控 ReAct 为内核）**
   - **Routing（意图与策略路由）** + **Guardrailed ReAct（受控工具循环）** + **Plan-and-Execute + HITL（规划与暂停确认）** + **Progressive Disclosure（渐进式披露）** + **CodeAct + Data-Native（代码即行动 + 数据血缘）** + **Evaluator–Optimizer（双阶反思校验）**（专题长报告再按需叠加 **Orchestrator–Workers**）。
3. **极简 `Core Agent Loop` + `HarnessPolicy` 双模驱动**
   - **前置低成本预检**：入口先跑毫秒级 **`check_answerable`**（核对必需业务实体/字面量覆盖度），库里完全无相关数据时 0 次 SQL 直接诚实拒答。
   - **断点续传与悬挂归一**：采用**极简自研异步循环 + 透明 PG 会话/步骤表**落库全状态（不引入 LangGraph，避免双写状态与黑盒，详见 [12-agent-layer-design-and-qa.md](./12-agent-layer-design-and-qa.md)）；恢复会话时自动执行 **`reconcile_dangling_tool_calls()`** 将进程崩溃遗留的未闭合工具调用归一为 `interrupted` 终态，杜绝 HTTP 400 锁死会话。
   - **动态条件提示词（`PromptComposer`）**：按当前 `active_tools`、`policy` 与入口渠道动态拼装 System Prompt，禁用某工具即同步抹除其规则说明。
   - **5 类外置纯函数硬刹车**：最大步数上限、连续非法参数上限、单工具累计报错上限、完全相同参数重复调用上限、连续复读步数上限。
   - **同一套内核由 `HarnessPolicy` 驱动双模**：
     - **`FastPolicy`（快路径，10~20s）**：步数上限 **12 步**（单锁 `sql_retry <= 3`），开放核心检索/取数/渲染工具，跳过大纲确认与大模型裁判，**但强制过 0-Token `answer_numbers` 数字溯源门禁**；
     - **`DeepPolicy`（深度报告，1~5min）**：步数上限 **25 步**，开放全量工具、分析方法 Skill 与按需容器沙箱，支持 HITL 大纲确认与独立 `Self-Judge` Post-Hook。
4. **三层解耦扩展架构（严防 Tool 爆炸）**
   - **固定原子工具 Tools（7~8 个）**：`retrieve_context`（单次打包返回指标+最优表+事件+Top Few-shot）、`load_skill`、`run_warehouse_sql`、`run_duckdb_sql`、`run_python_sandbox`、`render_report_block`、`ask_user`、`propose_memory`。
   - **热插拔技能库 Skills（不绑物理表名，内置目录 + 后台上传/PG 热覆盖）**：
     - **双层加载机制**：系统出厂内置 `skills/` 目录保证开箱即用；同时支持在 Web 后台上传或在线编辑存入 PostgreSQL 实现免发版热更新，运行时按 `个人/部门自定义（PG） > 企业后台发布（PG） > 出厂内置目录` 叠加加载，严格限定纯文本 Markdown 与经 Pydantic 校验的纯数据 JSON（禁可执行脚本）。
     - **专业图表模板 Skill**：由 `skill.md`（适用场景、所需数据列规范、解读要点）+ **纯 JSON 声明式渲染映射模板** 组成（内置双轴花费-ROAS、同期群留存热力图、订阅漏斗、归因瀑布图、象限散点图等）；
     - **分析方法 Skill**：沉淀资深分析师 SOP（异动归因拆解、Mix-Shift 结构分析、周期复盘框架，强制输出“先减法、配参照、带置信度的 A/B 可选项与 Owner，不替人拍板”）。
   - **数据驱动语义层**：全部业务事实由 Layer 1 动态注入。
5. **上下文精准预算与显式可控三层记忆**
   - **两级渐进预算（不混淆 Token 与字符）**：优先读接口实测 `usage.prompt_tokens` 并辅以保守估算兜底（不引入 `tiktoken`），有效预算封顶 `min(model_window, 128_000)`——**~60% 零成本折叠早期旧工具大输出**，**~80% 触发 `Fast` 结构化总结压缩**（保护核心语义/口径与存活 `DataObject` 血缘永不先裁，详见 [12-agent-layer-design-and-qa.md](./12-agent-layer-design-and-qa.md)）；单次工具观测输出上限 **8,000 字符 / 40 行**。
   - **显式可控三层记忆与严格冲突优先级**：`权限红线 > 企业认证口径 > 本次用户明确指令 > 个人确认偏好 > 部门默认偏好`。
     - 会话工作记忆：对话摘要 + `DataObject` 血缘账本（多轮追问支持纯视图 0 重查、局部改口径只重跑受影响半条链）；
     - 个人/部门长期偏好：采用「AI 提议 + 用户点确认后生效」，前端明确展示本次生效标签并支持一键开关/删除；
     - 企业口径红线：对话中涉及企业口径的纠偏**绝不**写入个人记忆，统一转交 Layer 6 治理流。
   - **4 类记忆分类失效**：Parquet `DataObject` TTL（如 24h）自动清理 + 跨天标脏；偏好冲突 `superseded` 覆盖 + 90 天未命中休眠；指标/Few-shot 强绑定版本与字段指纹联动失效；业务事件按查询时间窗口硬过滤。
6. **按需容器沙箱与声明式防 XSS 可视化体系**
   - **按需触发的无网络容器沙箱池**：90% 日常问数与图表仅靠 Doris/MySQL + DuckDB SQL 完成，**不启动沙箱**；仅当 AI 判断需要自定义 Python 统计/归因/拟合代码时，按需调用 `run_python_sandbox`，路由至预热无网络（`--network=none`）Docker/K8s 容器池（可选 gVisor），只读挂载对应 Parquet、限 CPU/RAM/30s 超时、用完销毁。高频成熟算法可沉淀为工具函数预装进沙箱镜像供 AI 直接 `import`。
   - **纯数据 `ChartSpec` + 图表资格矩阵 + 0ms 秒切**：`render_report_block` **严禁输出任何 ECharts JS 函数（彻底杜绝 XSS 与 JSON 崩溃）**，只输出经 Pydantic 校验的纯字段映射 `ChartSpec`（`chart_type`, `query_id`, `encodings`, `template_id`），由前端安全渲染器组装 ECharts 配置。前端结合 `DataObjectMeta` 的列类型与三态可加性维护 **「图表资格矩阵」**（例如不可加比率列自动禁用饼图/堆叠面积图），合法常规图表复用前端已缓存的 `query_id` **0ms 零 LLM 瞬切**；切换至需重构数据形态的高级分析模板时，一键指定目标图表 Skill 触发重算。

---

### Layer 4：可观测与合规审计层（标准 OpenTelemetry 接口，轻量可扩展）

坚持 **“标准接口先行、存储底座按需可插拔”**，避免提前背负 ClickHouse + Redis 运维重担：
- **统一 OpenTelemetry (OTel) 埋点层**：核心循环、检索、护栏、数仓执行、沙箱与模型调用全部按 OTel GenAI Semantic Conventions 输出标准 Span/Trace/Metrics。
- **默认轻量后端（零新增中间件）**：
  - **PostgreSQL 链路与合规审计表**：存储每次请求的完整 Trace 摘要、检索切片快照、Token/费用、用户评分，以及不可篡改的合规审计记录（用户/角色、原始与改写后 RLS SQL、涉及表、返回行数、耗时、PII 拦截记录）；
  - **Prometheus + Grafana**：紧盯 **P95 长尾延迟**、护栏各层拦截率、拒答率、Doris 慢查询占比与沙箱成功率；
  - **`structlog` 结构化日志**：全链路透传 `trace_id` / `session_id`。
- **平滑演进能力**：未来团队需要更强的可视化 Prompt 实验台与在线标注能力时，只需在配置中挂载 OTLP Exporter 即可**零业务代码改造**一键接入私有化 Langfuse / Jaeger / Grafana Tempo。

---

### Layer 5：评估层（防泄漏三层黄金评测与翻转账本）

基于仓库已预置的 `pytest -m eval` 与固定日期数据切片，构建严格划分 **`dev_tuning`（允许提炼经验）与 `heldout_golden`（绝对盲测防泄漏）** 的三层黄金评测集：
1. **L1 查数准确性评测（确定性实跑）**：对比预测 SQL 与金标 SQL 的实际执行结果集；每次变更语义、Prompt、Skill 或模型版本，输出 **逐题 `fixed`（修好）/ `broke`（改坏）翻转账本**，内置 5% API 失败健康门禁防限流噪音。
2. **L2 安全与护栏红队评测**：覆盖越权查表、RLS（含 `OR/CTE/UNION`）穿透测试、PII 侧信道探测、函数绕过 Doris 分区、三态可加性与双事实表扇出、以及库中缺失数据时的诚实拒答。
3. **L3 报告与归因质量评测**：校验报告正文数字与查询结果集的 100% 数值一致性、图表模板合法性，以及独立校准后的 `Self-Judge` + 定期人工盲评。

---

### Layer 6：迭代沉淀层（受控跨任务自进化）

严守 **「单次纠偏 ≠ 自动改全局」**：
1. **离线摩擦挖掘与纠偏采集**：定期聚类 OTel/PG 中的用户点踩、人工修改 SQL、护栏连续拦截、高频未收录黑话与高赞收藏报告；支持用户在点踩/提交正确 SQL 时一键生成标准化候选 Case。
2. **四类结构化候选提案池**：① 新增术语别名/业务规则/事件；② 指标口径修正或补全 `routes[]`；③ 晋升为 **`Certified` 黄金 Few-shot SQL**；④ 沉淀新图表模板或分析方法 Skill。
3. **审核 + 回归门禁 + 版本化发布**：对应业务域 Owner 在治理后台审阅，**自动触发 Layer 5 `heldout_golden` 盲测集回归**确认无退化（`broke == 0` 或可控）后，打标发布新版本并原子刷新 PG 索引，全程支持一键回滚。

---

### Layer 7：用户交互层与四角色模型网关

1. **全渠道交互体验**
   - **Web 双栏主工作台**：左侧多轮对话区（实时执行步骤流、可展开查看 SQL/召回口径/生效偏好标签、中途澄清或大纲确认）；右侧**交互式分析报告画布**（基于图表资格矩阵的 0ms 自由切图、一键切换专业图表模板、点击报告数字高亮溯源至对应数据行与口径、导出 PDF/Markdown/PNG/Excel、一键点踩纠偏直通 Layer 6）。
   - **IM 办公入口（钉钉/飞书/企微）**：面向管理层与业务群，支持轻量化问数与定时异动播报卡片，点击卡片免登直达 Web 工作台交互追问。
   - **只读 MCP Server**：无状态 OAuth 不透明令牌实时验权，仅暴露受治理的术语查询、可回答性预检与受控问数能力。
2. **统一 OpenAI 兼容模型网关 + 四角色解耦路由**
   - 抽象 4 个正交角色：`Reasoning`（主循环、规划、复杂 SQL/归因）、`Fast`（意图改写、对话压缩、流畅润色）、`Embedding`（语义向量检索）、`Judge`（独立证据裁判，可与主模型异构防盲区）。
   - 经薄模型路由网关隔离供应商：配合前置 PII 拦截与 40 行摘要截断，默认调顶级云端 API 保效果上限，随时可按角色或业务域无缝热切换至内网私有部署模型（vLLM/SGLang）。

---

## 四、端到端业务走查（Google 投放 + App 订阅两轮交互）

```mermaid
sequenceDiagram
    actor User as 投放运营 (美区权限)
    participant UI as Layer 7: Web 双栏工作台
    participant Agent as Layer 3: Core Loop + Skills
    participant Sem as Layer 1: 语义层 (PG)
    participant Data as Layer 2: 护栏 + Doris/Parquet/DuckDB + 沙箱
    participant Judge as Layer 3: Self-Judge

    Note over User,Judge: 第 1 轮：为什么上周美区 Google 投放 ROAS 突然跌了？帮我出分析报告
    User->>UI: 发起提问
    UI->>Agent: 携带角色权限 -> check_answerable 预检通过 -> 选 DeepPolicy
    Agent->>Sem: retrieve_context (零前置 Schema，单次打包召回)
    Sem-->>Agent: 返回 Certified ROAS + DWS/DWD 路径 + 业务规则(含7天成熟期提醒) + 涨价事件
    Agent->>Agent: load_skill (异动归因 SOP + 双轴花费-ROAS 与 归因瀑布图模板)
    Agent->>Data: run_warehouse_sql (分别查 Doris 花费与订阅收入)
    Data->>Data: 通用 AST 护栏(子查询包裹美区 RLS + 顶层 dt 分区 + 防扇出) + Doris EXPLAIN 预检
    Data-->>Agent: 全量结果写不可变 Parquet (obj_1, obj_2)，仅返前 40 行摘要给模型
    Agent->>Data: run_duckdb_sql (瞬时内存 DuckDB 加载 obj_1/obj_2 算 ROAS -> obj_3.parquet)
    Agent->>Data: 按需调用 run_python_sandbox (无网容器只读挂载 obj_3 做 Mix-Shift 拆解 -> obj_4.parquet)
    Data-->>Agent: 返回拆解摘要 + 0-Token answer_numbers 数字校验就绪
    Agent->>Judge: 交卷前独立上下文审证据链与归因严谨度
    Judge-->>Agent: 确认无均值乱加；标注近几日未满7天归因成熟期，涨价事件标为高嫌疑待核实线索
    Agent-->>UI: 流式交付图文报告 (纯数据 ChartSpec 渲染 ECharts + 可点击数字溯源 + A/B 建议)

    Note over User,Judge: 第 2 轮：第一张图切柱状图，且订阅收入剔除试用期重算 ROAS
    User->>UI: 前端按图表资格矩阵点击切柱状图 (0ms 复用 obj_3，零 LLM 调用)
    User->>UI: 追问：剔除试用期订单 (is_trial=0) 重算 ROAS
    Agent->>Agent: 读 PG DataObjectMeta 血缘: obj_1.parquet 直接复用，仅 obj_2/3/4 失效
    Agent->>Data: 仅重查 Doris 订阅表产出 obj_2_v2.parquet -> 瞬时 DuckDB 毫秒重算 obj_3_v2
    Agent-->>UI: 过 0-Token 数字溯源门禁后局部刷新图表与结论 (省掉 50% 数仓扫描)
```

---

## 五、推荐核心工程技术栈总览

紧贴仓库已有基线（**Python 3.12 + `uv` + `ruff` + `mypy` + `pytest` + Docker CI/CD**）：

| 架构模块 | 推荐核心技术选型 | 核心理由 |
| :--- | :--- | :--- |
| **后端主服务 & API** | Python 3.12 + FastAPI + Pydantic v2 + SSE | 与现有仓库完全一致，数据与 AI 生态最成熟 |
| **Agent 核心编排** | 极简自研异步循环 + 透明 PG 会话/步骤表 + 薄 `HarnessPolicy` | 零黑盒与双写撕裂，原生支持暂停恢复、悬挂归一与流式事件（见 [12 号文档](./12-agent-layer-design-and-qa.md)） |
| **元数据 & 语义底座** | PostgreSQL 17 + `pgvector` (`halfvec`) + SQLAlchemy Core | 单库多用，`pgvector` + 进程内 `BM25` 双路检索，零 `pg_trgm`/向量库/图库运维 |
| **中间状态与二次计算** | 不可变 Zstd Parquet（本地目录/已有 PG）+ 无状态瞬时 DuckDB (`:memory:`) + PyArrow | 兼顾多 Worker 断点续传、零 OOM 与毫秒级跨源 Join，零新增 MinIO |
| **SQL 护栏与引擎适配** | `sqlglot[c]`（90% 通用 AST）+ 可插拔 `WarehouseAdapter`（Doris / MySQL） | C 加速解析，一套护栏通吃多方言，引擎特化隔离在 10% Adapter |
| **按需代码隔离沙箱** | 独立预热无网络 Docker/K8s 容器池（可选 gVisor `runsc`） | 仅复杂统计按需启动，常规取数零开销，常规企业集群易落地 |
| **前端交互工作台** | Next.js (React + TypeScript) + Apache ECharts + Tailwind / shadcn | 纯数据 `ChartSpec` 零 XSS、支持资格矩阵与 0ms 秒切 |
| **可观测与审计** | 标准 OpenTelemetry (OTel) 接口 + PG Trace/审计表 + Prometheus + `structlog` | 零新增 ClickHouse/Redis 重型栈，未来可零代码插拔 Langfuse |
| **模型网关与评测** | OpenAI 兼容薄路由网关（4 角色解耦）+ `pytest -m eval`（`fixed/broke` 账本） | 云端/私有模型热切，CI 回归门禁无缝联动 |
