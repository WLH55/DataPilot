# DataPilot 企业级 Data Agent 整体架构设计文档（v2.1）

> **文档状态**：整体架构定稿并按 **MVP Steps 1–4 实装与 21 份已归档 OpenSpec** 同步校准（v2.1，2026-12-20）  
> **关联决策记录**：[07-datapilot-architecture-decisions.md](./07-datapilot-architecture-decisions.md)（ADR-01 ~ ADR-10） · [08-datapilot-project-structure-and-tech-stack.md](./08-datapilot-project-structure-and-tech-stack.md) · [09-datapilot-testing-and-review-strategy.md](./09-datapilot-testing-and-review-strategy.md) · [10-datapilot-mvp-design-qa.md](./10-datapilot-mvp-design-qa.md)  
> **前置调研基线**：[01-cappy](./01-cappy-deep-research.md) · [02-agentic-bi](./02-agentic-bi-deep-research.md) · [03-qwenpaw-2.0](./03-qwenpaw-data-2.0-deep-research.md) · [04-nvidia-auto-ontology](./04-nvidia-auto-ontology-deep-research.md) · [05-对比问答](./05-data-agent-comparison-and-qa.md) · [小红书](./小红书数据开发AI化实践-借助知识工程与本体语义层让AI读懂数据开发.md) · [高德上](./高德Data_Agent实践-从业务问题到可信数据（上篇）.md) / [高德下](./高德Data_Agent实践-从数字到业务决策（下篇）.md)  
> **适用范围**：面向 **Google 投放广告 + App 会员订阅 + 常规互联网产品分析** 场景，对接专职数仓团队维护的 **Apache Doris + MySQL** 只读数仓，提供「自然语言问数 → 自动取数分析 → 可视化交互报告（可维护专业图表模板 Skill + 用户 0ms 合法切换图表）」。

---

## 一、设计总纲：五大架构铁律与行业实践融合

从第一性原理出发，DataPilot 整套架构收敛为五条不可动摇的工程铁律：

1. **核心循环极简且 100% 业务无关**：`Core Agent Loop` 是纯粹的操作系统级内核（受控 ReAct 闭环 + 断点续传 + 6+1 硬刹车 + 上下文预算），**严禁把任何业务规则（如归因延迟天数、时区、多币种、特定表口径）写死进内核代码**；业务事实全进**语义层**，专业套路与图表模板全进**技能库（Skills）**，底层能力收敛为 **7 个已落地固定原子工具（Phase 2 预留第 8 个 `run_python_sandbox`）**。
2. **放行路径确定性化，诚实拒答高于一切**：只读拦截、子查询包裹 RLS、表/列白名单、顶层裸列分区裁剪、三态可加性/防扇出、以及全量覆盖快慢路径的 **0-Token 数字溯源核查** 全部由代码硬卡；查无此数或连续校验不过时明确拒答，绝不编造数字。
3. **计算瞬时化、状态外置化、渲染解耦化**：远程数仓负责大表分区粗筛，中间结果以不可变 Zstd Parquet 外置落盘（MVP 本地目录，多机集群规划扩展至共享盘/PG，零新增对象存储）；`run_duckdb_sql` 每次在 Python 侧校验读入 Arrow Table 并向全程 `enable_external_access=false` 的瞬时 `:memory:` DuckDB 零拷贝 `conn.register()` 完成跨源二次计算；90% 查询不启动容器沙箱，复杂统计规划由 AI 按需调用无网容器沙箱；前端统一由 Apache ECharts 按纯数据 `ChartSpec`（绑定 `obj_id`）渲染，实现常规图表 0ms 秒切。
4. **单主大脑统筹，拒绝多角色群聊**：由唯一 `Core Orchestrator` 统筹全局意图、记忆、血缘与叙事，仅在「隔离视角防盲区（`Self-Judge`）」「隔离检索噪音（`Explore`）」「多板块并发提速（`Parallel Worker`）」三类有硬收益场景下按需派生无状态受控子体。
5. **双时间尺度与极简运维底座**：会话内单次纠偏绝不自动污染全局规则；系统底座坚持**单库轻量 PostgreSQL 一库多用 + 标准 OpenTelemetry 可观测接口**，拒绝提前引入 Neo4j、Milvus、MinIO、ClickHouse 等重型运维组件。

### 六大行业实践融合与取舍矩阵

| 行业来源 | DataPilot 吸收的核心机制 | 明确舍弃的过度设计 |
| :--- | :--- | :--- |
| **Cappy 26.4.0** | 瞬时 `:memory:` DuckDB 二次 Join + 结果持久化重建、工具双份输出（40 行给模型/全量给前端）、动态工具裁剪 `PromptComposer`、5 类外置硬刹车、悬挂工具终态归一 | 放弃仅靠正则做 SQL 校验；放弃绑定不支持 Doris 的 MetricFlow |
| **Agentic BI** | 语义与执行双平面解耦、`sqlglot` 确定性硬护栏、局部回退重试（≤3）、只缓存 SQL 不缓存结果且命中必重过护栏、`Fail-Closed` 诚实拒答 | 放弃“一问一 SQL”的刚性单向管道（阻碍多步归因）与纯手工重手写 YAML |
| **QwenPaw-Data 2.0** | 双时间尺度隔离、企业口径与部门偏好作用域分离、`Skill-Hub` 事实与方法解耦、`Data-Native` 数据对象血缘、独立上下文 `Self-Judge`、Eval 防泄漏隔离 | 放弃重型独立四图 Cypher 图数据库与全自动无人审批改库 |
| **NVIDIA Auto-Ontology** | `check_answerable` 可回答性预检 + 字面量倒排锚点、零前置 Schema + `Not-in-View`、空结果三级探针 + 反 `SELECT NULL`、**0-Token `answer_numbers` 数字溯源**、无外键漂移快照、`fixed/broke` 翻转账本 | 放弃重型 8B Reranker；补齐其缺失的动态 RLS、DuckDB 二次计算、分析/图表 Skill 与容器沙箱 |
| **小红书 (OLA/DWA)** | 三层知识建模（本体/指标语义/物理映射）、单指标多路径 `routes[]` 选表、**跨层（DWD/DWS）定期数值对账**、真实需求评测集 | 放弃存量 ETL 逻辑血缘反推引擎（DataPilot 专注只读分析，不负责数仓 ETL 开发） |
| **高德 (上/下篇)** | 「降维取可信数 + 升维出业务判断」全链路、CFHL 框架、可得性核对、轻量事件自动采集旁路、先做减法再配参照、AI 提供带置信度的 A/B 可选项而非替人拍板 | 避免对简单即时查数强行跑全量重校验导致耗时飙升 |

---

## 二、全景七层架构与极简基础设施拓扑

系统基础设施严格收拢为 **1 个轻量 PostgreSQL 17（一库多用）+ 本地/已有共享 Parquet 存储 + 按需容器沙箱 + 统一模型网关**，可观测层面向 **标准 OpenTelemetry (OTel) 接口** 编程（默认复用 PG + Prometheus，零额外重型中间件，随时可零代码切接 Langfuse/Tempo）。

```mermaid
flowchart TB
    subgraph L7["Layer 7: 用户交互与全渠道接入层"]
        WEB["Web 自适应分屏工作台 (对话流 + 可调报告画布 + 0ms 合法切图 + 冻结快照)"]
        ADMIN["Web 治理后台 (MVP 只读巡检/用户审批; 完整 CRUD 演进中)"]
        IM["IM 办公入口 (钉钉/飞书/企微) [Phase 2]"]
        MCP["只读 MCP Server [Phase 2]"]
    end

    subgraph L3["Layer 3: Agent 核心层 (单主大脑 + 零业务逻辑内核)"]
        PRE["Pre-Hook: 身份权限 + check_answerable 预检 + auto/Fast/Deep 路由"]
        LOOP["Core Agent Loop (LangGraph + PG 断点续传 + 悬挂归一 + 6+1 硬刹车)"]
        TOOLS["固定原子工具集 (已落地 7 个; 第 8 个沙箱 Phase 2)"]
        SKILLS["热插拔 Skills (纯数据图表模板 Skill + 分析方法 SOP)"]
        MEM["显式可控三层记忆 (血缘工作记忆 + 方案B确认制偏好 + 分类失效)"]
        SUB["按需受控子体 (独立 Self-Judge 已落地; Explore / Parallel Worker Phase 2)"]
        BOX["按需预热无网络容器沙箱池 [Phase 2]"]
    end

    subgraph L1["Layer 1: 语义与本体层"]
        DRAFT["轻量起草与巡检器 (DDL 主键/熔断抽样/指纹漂移; 跨层对账 Phase 2)"]
        EVT["轻量只读事件同步旁路 [Phase 2]"]
        SEM["三层作用域资产 (企业本体与规则 / 多路径三态指标 / 部门与个人偏好)"]
        PG[("PostgreSQL 17 (单库 23 表: 业务/RBAC/Checkpointer/OTel审计/单表 semantic_embeddings+pg_trgm)")]
    end

    subgraph L2["Layer 2: 数据执行与安全护栏层"]
        GUARD["90% 通用 sqlglot AST 硬护栏 (只读 / 子查询包裹 RLS / 顶层分区 / 三态与扇出)"]
        ADAPTER["可插拔只读 WarehouseAdapter (Doris/MySQL + 10% 引擎成本预检与超时)"]
        STORE[("不可变 Zstd Parquet 存储 (MVP 本地目录; 多机共享盘/PG Phase 2)")]
        DUCK["无状态瞬时 DuckDB (:memory: 全程禁外部访问，Arrow 零拷贝 register 二次 Join)"]
        POST["后置门禁 (双份输出 40行/全量 + PII 掩码 + 反 SELECT NULL/0行探针 + 0-Token 数字溯源)"]
    end

    subgraph L456["Layer 4 / 5 / 6: 可观测 · 评估 · 受控迭代闭环"]
        OBS["Layer 4: 标准 OpenTelemetry + PG Trace/审计 + structlog (Prometheus/OTLP Phase 2)"]
        EVAL["Layer 5: 防泄漏黄金评测集与 Runner (tianji-evals-and-semantic-pack 演进中)"]
        EVO["Layer 6: 离线摩擦聚类 -> 提案审批 -> 回归发布 [Phase 2]"]
    end

    subgraph INFRA["外部基础设施"]
        LLM["统一 OpenAI 兼容模型网关 (Reasoning / Fast / Embed / Judge 四角色路由)"]
        DW[("企业只读数仓: Apache Doris (独立 Workload Group) + MySQL 只读从库")]
    end

    WEB & IM & MCP --> PRE --> LOOP
    ADMIN --> SEM --> PG
    DRAFT & EVT --> PG
    DRAFT -. "只读元数据与对账" .-> DW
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

### 当前落地阶段总览（2026-12-20 `simplify-to-core-qa-flow` 主链路收缩后）

| 架构层级 | 当前已落地主链路（精简稳定版） | 已移除 / 延后至按需重启 |
| :--- | :--- | :--- |
| **Layer 1 语义层** | DDL 起草器、PG 语义目录（`0001`–`0005`）、YAML/JSON `SemanticBundle` 导入导出、字段指纹对比 + `draft-commit` 事务内联动标脏受影响已认证指标（`incompatible` + `affected_metrics` 提示）、单表 `semantic_embeddings` 分桶 RRF + `pg_trgm` + `value_anchors` + 无 Embed 目录兜底 | 已移除 `skills/`、`semantic_events`、`check_answerable` 与零调用的 `detect_schema_drift()`；跨层数值对账、事件采集旁路按需延后 |
| **Layer 2 执行与护栏** | 4 道通用 `sqlglot[c]` AST 护栏（只读、子查询包裹 RLS、禁查列封锁、顶层分区、三态可加性与防扇出）+ 1 道引擎 `EXPLAIN` 成本预检、Doris/MySQL 只读适配器、本地不可变 Zstd Parquet、瞬时 `:memory:` DuckDB（Arrow 零拷贝注册）、40 行预览 + PII 掩码 + 0-Token 数字溯源、过期对象返回 HTTP `410 OBJECT_EXPIRED` | 已移除 SQL 缓存门禁（`validate_cached_sql`）、0 行探针（`build_zero_row_probes`）与冻结报告快照 |
| **Layer 3 Agent 内核** | 极简 **2 节点（`model ⇄ tools`）** LangGraph ReAct 内核、**3 道硬刹车**（`max_steps=15`、`max_sql_retries=3`、连续重复调用 `max_consecutive_repeats=2`）、固定 **4 个原子工具**（`retrieve_context` / `run_warehouse_sql` / `run_duckdb_sql` / `render_report_block`）、`PromptComposer` 历史预算截断、循环末尾 0-Token 数字溯源钩子（1 次重写 + 兜底摘要） | 已移除 `AsyncPostgresSaver` 断点续传、`Fast/Deep` 拆模、HITL 大纲确认、`ask_user`、`propose_memory` / `user_preferences`、`Self-Judge` 与 `sandbox/` 占位 |
| **Layer 4 可观测** | 标准 `opentelemetry-api/sdk` + `setup_telemetry()` + `PostgresSpanExporter`（已接入 `app.py` 与 `AgentOrchestrator`，含异常路径将真实 `spans_json` 落入 `audit_traces`）+ `sql_audit_logs` + `structlog` + 管理台 Trace 点击展开步骤耗时 | `prometheus-client` `/metrics`、OTLP Exporter（Langfuse/Tempo）按需延后 |
| **Layer 5 / 6 评测进化** | 天机业务模块化评测集与 `scripts/run_evals.py` | 已移除 `evolution/` 占位目录 |
| **Layer 7 交互与网关** | FastAPI REST/SSE、`.env` 种子管理员 + 管理员单事务开户 + `HttpOnly` Cookie + 双锁 CSRF、角色并集 + 用户 RLS（纯 PG 分域 `auth_store.py`/`rbac_store.py`/`chat_store.py` + 薄门面 `store.py`）、Next.js 15 + ECharts 自适应分屏工作台（**7 类 `ChartType`** + 资格矩阵 0ms 切图）、5 面板 `/admin` 管理台（含模型配置池、级联选择器与全类型一键认证） | 已移除部门两级治理（及 2 处越权漏洞）、`/setup`、`/register`、审批流、`我的报告` 与前端导出/溯源点击高亮 |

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
     - **多路径选表 `routes[]`（借鉴小红书）**：同一指标在 Doris DWD 明细表与 DWS 日汇总表共存时，声明各路径支持的维度与单日量级，选路时**先校验维度覆盖、再选扫描成本最低的表**。
   - **部门与个人作用域层（Workspace Scope）**：隔离投放组、产品组、管理层的默认拆解维度与常用看数视角，严禁覆盖企业统一指标公式。
2. **轻量冷启动、业务事件与双轨漂移守护**
   - **轻量采样起草器（不引入重型 8B Reranker）**：面向数仓表（MVP 默认扫描当前库 `BASE TABLE`/`VIEW`，支持按前缀/白名单收敛），**直接解析 Doris `SHOW CREATE TABLE`（`UNIQUE`/`AGGREGATE`/`DUPLICATE`/`PRIMARY KEY` 与 `PARTITION BY`）与 MySQL 主键作为真实复合主键**；对非复杂类型列做 3 次超时熔断采样与 100% `strptime` 日期格式校验，自动抽取高频低基数 `value_anchors`，产出 `draft` 初稿并支持 `SemanticBundle` YAML/JSON 批量导入导出（最新分区均匀采样与隐式关联探测留作 Phase 2 增强）。
   - **人工认证与双轨漂移守护**：Owner 审核将资产从 `draft` 升为 **`certified`**（`certified` 资产受保护，不被后续起草自动覆盖；完整 Web 6 页签治理台与不可变版本快照正在演进/规划中）。巡检机制分两轨：
     1. **结构漂移检测（已落地）**：无外键列指纹快照监控数仓表列增删改类型，变化即把受影响的 `certified` 表与关联资产标红 `incompatible` 并阻断旧 Few-shot/缓存；
     2. **跨层数值对账（Phase 2，借鉴小红书）**：定期抽样 `T-7` 窗口比对同一指标下各 `routes[]`（如 DWS vs DWD）总额，偏差超阈值（1%~3%）自动告警，防静默 ETL 逻辑漂移。
   - **轻量只读事件自动采集旁路（Phase 2，借鉴高德下篇）**：除人工维护 `semantic_events` 外，规划通过极简只读 Webhook/同步脚本对接发版通知、Google Ads 变更日志表、公共节假日 API 及 IM `/event` 快捷录入。
3. **混合检索索引（单库 PostgreSQL）**
   - 依托 PG **单表 `semantic_embeddings`**（不定维 `HALFVEC()` + `dimensions` + `collection` 逻辑隔离 `table` / `column` / `term` / `metric` / `fewshot` 5 类向量集合；万行内直接顺序余弦扫描，规模扩大后按固定维建 HNSW 表达式索引）+ **`pg_trgm`**（标识符/黑话三元组）+ **`value_anchors`**（高频维度字面量倒排锚点，独立槽位返回）；**不单建独立关系边表**，资产间关联通过 `routes[]`、`related_tables`、`applies_to_tables`、`affected_tables` 与 `value_anchors.table_id` 直接展开。
   - **分桶同 ID RRF 与无 Embed 目录兜底**：仅在同类同主键集合内部对向量与 `pg_trgm` 做 RRF 融合（严禁跨类混排）；表/列/术语/指标在 `certified + draft` 活跃态检索以支撑冷启动可用（Few-shot 原则上严格限定 `certified`）；未启用 `Embed` 模型且活跃表 `<= 50` 时，自动附带紧凑 `catalog_directory` 兜底供 LLM 选表。

---

### Layer 2：数据执行与安全护栏层（可信取数、权限防线与无状态二次计算）

1. **两层账号解耦与可插拔只读数仓适配器（`WarehouseAdapter`）**
   - **两层账号模型**：底层由管理员配置 DBA 分配的只读服务账号（密码经 `MultiFernet` 加密落库，严禁明文入库或入日志）；应用层 MVP 落地为本地邮箱 + `hashlib.scrypt` 注册审批（`pending_approval` 默认零权限）+ 纯 `HttpOnly; SameSite=Lax` 不透明 Session Cookie（`dp_session`，PG 存 SHA-256 哈希，无 Bearer Token）+ 双锁 CSRF（`Origin` 白名单 + `X-Requested-With: DataPilot`），并通过 `AuthProvider` 协议预留未来企业 SSO/IM 接入。权限拆分为**角色级表/列/PII/`required_rls_columns` 策略 + 用户级 `user_rls_scopes`**，请求级实时组装 `UserContext`（缺必填 RLS 整表 Fail-Closed 剔除，多角色 PII 取并集）。
   - **统一引擎接口**：首批实现 `DorisAdapter`（绑定独立 `Workload Group` 资源隔离防打死公司看板，拉黑外部 `mysql_catalog.*` 联邦库防穿透在线交易库，建连强制 `SET query_timeout` 与 `exec_mem_limit`）与 `MySQLAdapter`（连只读从库，设 `SET SESSION TRANSACTION READ ONLY` 与 `max_execution_time`），预留统一接口随时扩展其他数仓。
2. **计算瞬时化 + 状态外置 Parquet + 无状态 `:memory:` DuckDB**
   - **状态外置（彻底解决多 Worker 断点续传与 OOM）**：每次远程 SQL 或二次计算产出的全量结果，**立即原子写入不可变 Zstd Parquet**（MVP 存本地挂载目录，多机集群规划扩展至公司共享盘或 PG，**零新增 MinIO/OSS**）。PG Checkpoint State 只存轻量 `DataObjectMeta`（`obj_id`、上游血缘、过滤签名、Parquet URI、Schema、行数）；同时为历史报告额外落一份有界**冻结快照**（`chat_turns.chart_snapshots_json`，单对象 ≤ 2,000 行），保证 24h Parquet TTL 清理后历史报告仍可读且支持 0ms 切图。
   - **瞬时无状态 DuckDB**：`run_duckdb_sql` 不常驻内存连接——先经 `validate_duckdb_sql` AST 拦截非只读与外部文件函数（禁用 DuckDB 内 `read_parquet`/`COPY`），再由 Python 侧经 `ParquetStore` 路径防穿越校验读取白名单对象 Arrow Table，最后现拉全程 `enable_external_access=false`（限 `memory_limit`、`threads`）的全新 `:memory:` DuckDB，通过零拷贝 `conn.register(obj_id, arrow_table)` 完成跨 Doris/MySQL 二次 Join 或双事实表分开聚合关联，在 `finally` 中立即销毁（上传 CSV 拼表为 Phase 2 规划）。
   - **工具双份输出（Dual Output）**：仅向 LLM 返回截断后的前 **40 行**（单格 ≤ 200 字符、总文本 ≤ 8,000 字符）+ 总行数元数据；全量 Parquet 供前端图表渲染、DuckDB 二次计算与未来沙箱只读读取。
3. **90% 通用 `sqlglot` AST 硬护栏 + 10% `Adapter` 引擎成本预检**
   所有发往数仓的 SQL（含 SQL 缓存命中——`build_sql_cache_key`/`validate_cached_sql` 纯函数门禁已落地，Key 强绑定规范化 SQL + `rls_policy_hash` + `semantic_version` 且命中必重过护栏；PG 缓存存储表为 Phase 2 规划）必须串行通过：
   - **① 语法与只读闸（通用）**：`sqlglot.parse_one(sql, read=adapter.dialect)` 解析完整 AST，严禁多语句、任何 DDL/DML 写操作及危险系统函数。
   - **② 视野门禁、列封锁与「子查询包裹式」RLS 改写闸（通用）**：
     - 校验联邦目录黑名单、授权表白名单、`Not-in-View`（防盲猜未检索表）与物理表禁 `SELECT *`；
     - 禁止访问列与 `is_pii: true` 高敏列在 **执行前** 严禁出现在 `SELECT/WHERE/GROUP BY/ORDER BY/HAVING` 任何位置（防侧信道枚举）；
     - 通过 `sqlglot.optimizer.scope.traverse_scope` 将 SQL 中每一处物理 `exp.Table` 整节点替换为显式投影安全子查询 `(SELECT <allowed_columns - pii_columns> FROM db.tbl WHERE <RLS条件>) AS alias`，兼容 Doris `LATERAL VIEW EXPLODE` 与 CTE 别名遮蔽，从根源上 100% 免疫 `OR`、`CTE`、`UNION ALL`、`LEFT JOIN` 权限绕过。
   - **③ 顶层合取分区裁剪闸（通用）**：配置了分区键（支持 `date` 与 `int_yyyymmdd`）的大表，要求分区条件必须位于 `WHERE` 顶层 `AND` 合取链且为裸列比较（严禁 `DATE_FORMAT(dt)` 套函数或混入 `OR` 分支）并受按表配置的最大日期跨度约束。
   - **④ 三态可加性与防扇出闸（通用）**：拦截非可加比率误用 `AVG()`、拦截半可加指标沿时间列 `SUM()`、检查必带过滤条件；基于引擎真实复合主键元数据与 Chasm Trap 规则，拦截单 `SELECT` 直连 $\ge 2$ 张事实表未各自先 CTE 预聚合的扇出翻倍（同时放行完整复合主键 1:1 精确对齐的双事实表关联）。
   - **⑤ 引擎专属物理成本预检闸（10%，封装在 `adapter.check_cost(sql)`）**：通用护栏不写引擎判断分支，统一调用适配器——`DorisAdapter` 解析原生 `EXPLAIN` 核对命中分区数（`partitions=hit/total`）并一票否决无条件 `NESTED LOOP JOIN`；`MySQLAdapter` 解析 `EXPLAIN FORMAT=JSON` 拦截超阈值全表扫并放行小维度表。
4. **务实两档隐私 + 后置体检 + 全量 0-Token 数字溯源 + Fail-Closed**
   - **务实两档隐私（不做过度哈希假名化）**：普通内部业务 ID（`user_id`、`order_id`、`campaign_id`）正常查询连表；仅真正的高敏明文列（手机号、邮箱、真实姓名等）标 `is_pii: true` 禁止进入模型上下文或展示前掩码。
   - **后置轻量体检**：反无表常量 `SELECT NULL` 作弊拦截；0 行结果自动触发**三级单条件谓词探针**（定位哪个字面量大小写/格式失配，探针同样过护栏）。
   - **全量 0-Token `answer_numbers` 数字溯源门禁（覆盖 Fast 与 Deep 双路径！）**：借鉴 NVIDIA，在交付给用户前用确定性代码（~10ms、0 Token）比对正文所有关键数值与 `DataObject` 原始单元格、百分数等价及单步派生集合，发现数字幻觉立即打回修正 1 次，仍不符则确定性降级吐出精确格式化数据摘要。
   - **失败三档处置**：瞬时故障（`RetryableTransientError`）指数退避重试；护栏/参数可恢复错误（`RecoverableToolError`）局部重写 SQL（上限 3 次）；安全/权限越界或连续不过直接 **`Fail-Closed`（`FailClosedError`）诚实拒答**。

---

### Layer 3：Agent 核心层（单主大脑 + 极简业务无关内核 + 图表 Skill）

1. **Agent 拓扑定位：单主大脑统筹 + 3 类按需隔离专用子体**
   - 坚决弃用拟人化多角色 Agent 串行传话（防失真、可靠性连乘衰减与延迟翻倍），由唯一 **`Core Orchestrator`（主大脑）** 统筹全局。
   - 严格按「隔离上下文防盲区/防噪音」或「并发提速」第一性原理，仅按需派生 3 类无状态受控子体：
     - **① 独立裁判 `Self-Judge`（已落地）**：仅深度报告交付前（Post-Hook）在独立上下文运行，不读主大脑思维链，核查统计逻辑（如重叠人群均值不可相加）与因果证据链；当复审后仍有残余风险或裁判模型超时不可用时，保留已通过 0-Token 校验的报告并在文首前置可见「独立审计风险提示」横幅。
     - **② 只读探索 `Explore`（Phase 2）**：仅在大规模表空间/多文档模糊排查时按需拉起，仅返回精炼表清单与口径摘要。
     - **③ 并行下钻 `Parallel Worker`（Phase 2）**：仅在多板块专题长报告时按大纲并发分析；严格使用隔离命名空间（`w{idx}_obj_{n}`）、共享全局 `RunBudget` 费用上限与 Doris 并发信号量（≤3），仅回传压缩结构化章节对象（`SectionArtifact`）。
2. **六大经典 Agent 设计模式组合（以受控 ReAct 为内核）**
   - **Routing（意图与策略路由）** + **Guardrailed ReAct（受控工具循环）** + **Plan-and-Execute + HITL（规划与暂停确认）** + **Progressive Disclosure（渐进式披露）** + **CodeAct + Data-Native（代码即行动 + 数据血缘）** + **Evaluator–Optimizer（双阶反思校验）**（专题长报告再按需叠加 **Orchestrator–Workers**）。
3. **极简 `Core Agent Loop` + `HarnessPolicy` 双模驱动**
   - **前置低成本预检与模式路由**：入口支持**显式优先（`fast` / `deep`）+ `auto` 启发式/分类器路由**，并先跑毫秒级 **`check_answerable`**（核对必需业务实体/字面量覆盖度），库里完全无相关数据时 0 次 SQL 直接诚实拒答。
   - **断点续传与悬挂归一**：基于 **LangGraph + `AsyncPostgresSaver`**（连接池收敛于 `db/checkpointer.py` 注入）落库全状态；恢复会话时自动执行 **`reconcile_dangling_tool_calls()`** 将进程崩溃遗留的未闭合工具调用归一为 `interrupted` 终态，杜绝 HTTP 400 锁死会话。
   - **3 段 KV-Cache 动态提示词（`PromptComposer`）**：固定按「① 静态前缀（按 `active_tools` 与 `policy` 动态拼装，禁用工具同步抹除规则） / ② 受保护工作记忆板（口径、偏好、血缘、已加载 Skill） / ③ 可压缩对话历史」三段拼装，最大化云端 Prompt KV-Cache 命中率。
   - **6+1 外置纯函数硬刹车**：6 类循环硬刹车（最大步数上限、`max_sql_retries=3`、连续非法参数上限、单工具累计报错上限、完全相同参数重复调用上限、连续复读步数上限）+ 第 7 类 Deep 大纲修订次数上限（默认 3 次）。
   - **同一套内核由 `HarnessPolicy` 驱动双模（流式透明度与后置校验并重）**：运行期实时透传 `sql_executed` 等进度事件，但**最终正文必须等待 0-Token（+ Deep `Self-Judge`）通过后才向前端流出**：
     - **`FastPolicy`（快路径，10~20s）**：步数上限 **12 步**，允许 `load_skill` 加载图表模板、仅拦截 `SkillKind.ANALYSIS` 分析 SOP（`SKILL_DISABLED_IN_FAST_MODE`），跳过大纲确认与大模型裁判，**强制过 0-Token `answer_numbers` 数字溯源门禁**；
     - **`DeepPolicy`（深度报告，1~5min）**：步数上限 **25 步**，开放分析方法 Skill（`allow_sandbox=True` 为 Phase 2 预留开关），在 **`retrieve_context` 锚定后** 生成大纲走 HITL 暂停确认（支持 `approve`/`revise`/`cancel` 及无头评测 `auto_approve_outline=True`），交付前经 0-Token + 独立 `Self-Judge` 双校验。
4. **三层解耦扩展架构（严防 Tool 爆炸）**
   - **固定原子工具 Tools（已落地 7 个 + Phase 2 预留 1 个）**：已落地 `retrieve_context`（单次打包返回指标+最优表+事件+Few-shot）、`load_skill`、`run_warehouse_sql`、`run_duckdb_sql`、`render_report_block`、`ask_user`、`propose_memory`；第 8 个 `run_python_sandbox` 规划于 Phase 2 接入。
   - **热插拔技能库 Skills（`SkillRegistry` 位于 `semantic/`，内置目录 + PG 热覆盖）**：
     - **双层加载机制**：系统出厂内置 `skills/` 目录保证开箱即用；同时支持通过 PG `skills` 表实现免发版热更新（在线上传 UI 为 Phase 2），运行时严格按 4 级优先级 **`user > department > enterprise > builtin`** 叠加加载，严禁包含可执行 JS、Python 脚本或可执行代码围栏。
     - **专业图表模板 Skill**：磁盘约定 `skills/charts/<skill_key>.md`（含 YAML frontmatter）+ `<skill_key>.json`（`ChartTemplateConfig` 纯数据映射），当前出厂内置 **4 套**（`dual_axis_spend_rate`、`cohort_retention_heatmap`、`conversion_funnel`、`attribution_waterfall`；象限散点图待后续扩充）；
     - **分析方法 Skill**：磁盘约定 `skills/analysis/<skill_key>.md`，当前出厂内置 **3 套**通用 SOP（`anomaly_attribution_sop`、`mix_shift_decomposition_sop`、`period_comparison_sop`，不硬编码具体物理表名）。
   - **数据驱动语义层**：全部业务事实由 Layer 1 动态注入。
5. **上下文精准预算与显式可控三层记忆**
   - **双层清晰预算 + 60% 三级梯度压缩**：总上下文窗口按 `tiktoken` 真实计 Token（保护静态前缀与工作记忆板永不先裁），超 **60%** 按三级梯度减负——**T1** 大结果外置 Parquet → **T2** 0-Token 观察掩码（折叠早期大块工具输出、完整保留近 3 轮） → **T3** `Fast` 模型 4 段滚动摘要（无损保留存活 `DataObject` 血缘与已确认口径）；单次工具观测输出上限 **8,000 字符 / 40 行**。
   - **显式可控三层记忆与严格冲突优先级**：`权限红线 > 企业认证口径 > 本次用户明确指令 > 个人确认偏好 > 部门默认偏好`。
     - 会话工作记忆：滚动摘要 + `DataObject` 血缘账本（支持 `replaces_obj_id` 局部改口径只重跑受影响半条链）；
     - 个人/部门长期偏好（方案 B 纵深防御）：采用「AI 提议（`propose_memory`）+ 用户点确认后生效」，强制 **4 类白名单前缀（`display.`/`report.`/`filter.`/`format.`）+ `<=120` 字符短值禁公式/多句文本 + `semantic_metrics` 跨表撞库 + `memory/` 14 个保留命名空间黑名单**，前端明确展示并支持一键确认/停用/删除；
     - 企业口径红线：对话中试图篡改企业认证口径的提议会被 `Fail-Closed` 拦截，绝不写入个人记忆（未来对接 Layer 6 治理提案流）。
   - **4 类记忆分类失效**：Parquet `DataObject` TTL（如 24h）清理 + 跨天标脏；偏好冲突 `superseded` 覆盖 + 90 天未命中休眠；指标/Few-shot/缓存强绑定版本与字段指纹联动失效；业务事件按查询时间窗口硬过滤。
6. **按需容器沙箱（Phase 2）与声明式防 XSS 可视化体系**
   - **按需触发的无网络容器沙箱池（Phase 2 规划）**：90% 日常问数与图表仅靠 Doris/MySQL + DuckDB SQL 完成，**不启动沙箱**；复杂自定义 Python 统计/归因/拟合规划由 `run_python_sandbox` 路由至预热无网络（`--network=none`）Docker/K8s 容器池（可选 gVisor），只读挂载 Parquet、限 CPU/RAM/30s 超时、用完销毁。
   - **纯数据 `ChartSpec` + 后端单一事实源图表资格矩阵 + 0ms 秒切**：`render_report_block` **严禁输出任何 ECharts JS 函数（彻底杜绝 XSS 与 JSON 崩溃）**，只输出经 Pydantic 校验的纯字段映射 `ChartSpec`（`chart_type`, `obj_id`, `title`, `encodings`, `template_id`, `note`，覆盖固定 12 类 `ChartType`），由后端 `core/contracts.py` 作为单一事实源计算 `eligible_chart_types`（例如不可加比率列自动禁用饼图/堆叠面积图），前端安全渲染器组装 ECharts 配置并复用已缓存/冻结快照的 `obj_id` 数据实现 **0ms 零 LLM 瞬切**（高级图表 Skill 重算切换为 Phase 2）。

---

### Layer 4：可观测与合规审计层（标准 OpenTelemetry 接口，轻量可扩展）

坚持 **“标准接口先行、存储底座按需可插拔”**，避免提前背负 ClickHouse + Redis 运维重担：
- **统一 OpenTelemetry (OTel) 埋点层（已落地）**：核心循环、检索、护栏、数仓执行与模型调用按 OTel 规范输出标准 Span/Trace。
- **默认轻量后端（零新增中间件）**：
  - **PostgreSQL 1:N 链路与合规审计表（已落地）**：`audit_traces`（单次请求主账：用户/部门、模式、状态、Token、耗时、Spans/元数据）与 `sql_audit_logs`（每次过护栏/查库明细：方言、原始与改写后 SQL、涉及表、`rls_rewritten`、放行/拦截裁决、返回行数与耗时；用户评分与费用估算列规划于 Phase 2）；
  - **`structlog` 结构化日志（已落地）**：全链路 contextvars 透传 `trace_id` / `session_id`；
  - **Prometheus + Grafana（Phase 2）**：紧盯 **P95 长尾延迟**、护栏各层拦截率、拒答率、Doris 慢查询占比与沙箱成功率。
- **平滑演进能力（Phase 2）**：未来团队需要更强的可视化 Prompt 实验台与在线标注能力时，只需安装并挂载 OTLP Exporter 即可**零业务代码改造**一键接入私有化 Langfuse / Jaeger / Grafana Tempo。

---

### Layer 5：评估层（防泄漏三层黄金评测与翻转账本 · 演进中）

> **当前阶段**：模块化业务评测集与 `scripts/run_evals.py` 自动化评测执行器正在 `tianji-evals-and-semantic-pack` 变更中重构落地。

基于 `pytest -m eval` 与固定日期数据切片，构建严格划分 **`dev_tuning`（允许提炼经验）与 `heldout_golden`（绝对盲测防泄漏）** 的三层黄金评测集：
1. **L1 查数准确性评测（确定性实跑）**：对比预测 SQL 与金标 SQL 的实际执行结果集；每次变更语义、Prompt、Skill 或模型版本，输出 **逐题 `fixed`（修好）/ `broke`（改坏）翻转账本**，内置 5% API 失败健康门禁防限流噪音。
2. **L2 安全与护栏红队评测**：覆盖越权查表、RLS（含 `OR/CTE/UNION`）穿透测试、PII 侧信道探测、函数绕过 Doris 分区、三态可加性与双事实表扇出、以及库中缺失数据时的诚实拒答。
3. **L3 报告与归因质量评测**：校验报告正文数字与查询结果集的 100% 数值一致性、图表模板合法性，以及独立校准后的 `Self-Judge` + 定期人工盲评。

---

### Layer 6：迭代沉淀层（受控跨任务自进化 · Phase 2 规划）

严守 **「单次纠偏 ≠ 自动改全局」**（`src/datapilot/evolution/` 目前为占位模块，规划于 Phase 2 实现）：
1. **离线摩擦挖掘与纠偏采集**：定期聚类 OTel/PG 中的用户点踩、人工修改 SQL、护栏连续拦截、高频未收录黑话与高赞收藏报告；支持用户在点踩/提交正确 SQL 时一键生成标准化候选 Case。
2. **四类结构化候选提案池**：① 新增术语别名/业务规则/事件；② 指标口径修正或补全 `routes[]`；③ 晋升为 **`Certified` 黄金 Few-shot SQL**；④ 沉淀新图表模板或分析方法 Skill。
3. **审核 + 回归门禁 + 版本化发布**：对应业务域 Owner 在治理后台审阅，**自动触发 Layer 5 `heldout_golden` 盲测集回归**确认无退化（`broke == 0` 或可控）后，打标发布新版本并原子刷新 PG 索引，全程支持一键回滚。

---

### Layer 7：用户交互层与四角色模型网关

1. **全渠道交互体验**
   - **Web 自适应分屏工作台与管理台（已落地）**：
     - 左侧会话/报告/偏好导航 + 多轮对话区（SSE 实时步骤流、透明展示 `sql_executed`、HITL 大纲确认与 `ask_user` 追问卡片）；空态居中，出图后自动滑出右侧可调宽度/全屏**交互式分析报告画布**（基于 `eligible_chart_types` 0ms 自由切图、点击正文数字高亮溯源至对应表格行与单元格、历史报告冻结快照透明降级、导出 **PNG / UTF-8 BOM CSV / Markdown**）；
     - 经 Next.js 同源流式代理（`/api/[...path]`）对接 FastAPI；`/admin` 现已落地 3 页签管理台（用户注册审批与权限/RLS 绑定 + 角色政策只读浏览 + 审计/数据源/语义表只读巡检）；完整的零用户 `/setup`、二级部门治理及数据源/语义/模型在线 CRUD 正在 `platform-governance-console` 中设计演进；
     - 报告分享页、PDF/Excel 导出与“一键点踩纠偏直通 Layer 6”规划于 Phase 2。
   - **IM 办公入口（钉钉/飞书/企微 · Phase 2）**：面向管理层与业务群，支持轻量化问数与定时异动播报卡片，点击卡片免登直达 Web 工作台交互追问。
   - **只读 MCP Server（Phase 2）**：无状态 OAuth 不透明令牌实时验权，仅暴露受治理的术语查询、可回答性预检与受控问数能力。
2. **统一 OpenAI 兼容模型网关 + 四角色解耦路由（已落地核心路由；在线热切演进中）**
   - 抽象 4 个正交角色：`Reasoning`（主循环、规划、复杂 SQL/归因）、`Fast`（意图路由、对话滚动摘要、轻量润色）、`Embed`（语义向量检索，**严格显式开启**，绝不把聊天模型发往 `/embeddings`）、`Judge`（独立证据裁判，可与主模型异构防盲区）。
   - MVP 采用**单默认配置兜底 + 按角色环境变量覆盖**与 `tenacity` 瞬时故障指数退避重试；PG 加密存储 4 角色配置与免重启运行时热切换（含内网 vLLM/SGLang 切换）正在 `platform-governance-console` 中演进。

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
    Agent->>Data: run_duckdb_sql (Python 读 Arrow 零拷贝注册进瞬时 DuckDB 算 ROAS -> obj_3.parquet)
    Note over Agent,Data: Phase 2 复杂统计场景可按需追加 run_python_sandbox (无网容器只读挂载 obj_3 -> obj_4.parquet)
    Data-->>Agent: 返回摘要 + 0-Token answer_numbers 数字校验就绪
    Agent->>Judge: 交卷前独立上下文审证据链与归因严谨度
    Judge-->>Agent: 确认无均值乱加；标注近几日未满7天归因成熟期，涨价事件标为高嫌疑待核实线索
    Agent-->>UI: 校验通过后流式交付图文报告 (纯数据 ChartSpec 绑定 obj_3 + 可点击数字溯源 + 冻结快照)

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
| **后端主服务 & API** | Python 3.12 + FastAPI + Pydantic v2 + `sse-starlette` + `uvicorn` | 已落地；Pydantic v2 统一全栈契约，SSE 支撑步骤流与 HITL 暂停恢复 |
| **Agent 核心编排** | LangGraph + `AsyncPostgresSaver` + 自定义薄 `HarnessPolicy` | 已落地；原生 PG 断点续传、6+1 硬刹车与 3 段 KV-Cache Prompt |
| **元数据 & 语义底座** | PostgreSQL 17 + `pgvector` (`halfvec`) + `pg_trgm` + SQLAlchemy 2.0 Core + `psycopg3` | 已落地 23 表；单库多用，零 ORM、零 `asyncpg`、零额外向量/图库 |
| **中间状态与二次计算** | 不可变 Zstd Parquet（本地目录）+ 无状态瞬时 DuckDB (`:memory:` + Arrow 零拷贝) + PyArrow | 已落地；兼顾多 Worker 断点续传、零 OOM 与毫秒级跨源 Join，零新增 MinIO |
| **SQL 护栏与引擎适配** | `sqlglot[c]`（90% 通用 AST）+ 可插拔 `WarehouseAdapter`（Doris / MySQL） | 已落地；C 加速解析，一套护栏通吃多方言，引擎特化隔离在 10% Adapter |
| **按需代码隔离沙箱** | 独立预热无网络 Docker/K8s 容器池（可选 gVisor `runsc`） | **Phase 2 规划**；仅复杂统计按需启动，常规取数零开销 |
| **前端交互工作台** | Next.js 15 + React 19 + TypeScript + Tailwind CSS v4 + Apache ECharts + Vitest | 已落地；纯数据 `ChartSpec` 零 XSS、支持资格矩阵 0ms 秒切与溯源高亮 |
| **可观测与审计** | 标准 `opentelemetry-api/sdk` + PG 1:N 审计表 + `structlog`（Prometheus/OTLP 为 Phase 2） | 核心链路已落地；零新增 ClickHouse/Redis，未来可零代码插拔 Langfuse |
| **模型网关与评测** | OpenAI 兼容薄路由网关（4 角色单默认 + Embed 显式开启）+ `tenacity` + `tiktoken` | 网关已落地；模块化 `evals/` 与 `fixed/broke` Runner 正在演进中 |
