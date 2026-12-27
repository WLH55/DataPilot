# NVIDIA Auto-Ontology 深度架构调研：面向 AI Agent 的自动化本体冷启动与零前置 Schema 确定性护栏

> **调研基准**：英伟达官方开源仓库 [`NVIDIA/auto-ontology`](https://github.com/NVIDIA/auto-ontology)（`v1.4.0`，1,626 个源码文件全量检视）与配套评测套件 [`NVIDIA/auto-ontology-eval`](https://github.com/NVIDIA/auto-ontology-eval)（`v0.1.0`，锁定上游提交 `8bb47f29`，基于 NeMo Gym `0.7.0`）  
> **核心标签**：`两阶段自动本体编译` · `反统计巧合语义外键` · `无外键口径漂移快照` · `pgvector halfvec HNSW` · `零前置 Schema ReAct` · `四大 0-Token 确定性护栏` · `Apache Ossie 开放互通` · `NeMo Gym 双臂受控消融`  
> **面向 DataPilot（Apache Doris + Google 产品数据）的核心启示**：它完美补上了前序三套方案（Cappy / Agentic BI / QwenPaw-Data 2.0）最缺的**“遗留库零手工冷启动起草器”**与**“既保留自由 ReAct 多跳灵活性、又用 0-Token 代码硬闸封死扇出翻倍与空结果作弊”**的中间态解法；其无外键口径漂移快照、Apache Ossie YAML 规范与 `fixed/broke` 逐题翻转评测账本可直接复刻进 DataPilot。

> **两句话顶层摘要（Top-Line Summary）**  
> **NVIDIA Auto-Ontology**（`v1.4.0`，Apache-2.0）通过“数据库采样画像与两阶段自动本体编译 + 业务专家认证治理 + 零前置 Schema 的 ReAct 检索与四大确定性代码护栏”闭环，系统性弥合了企业底层物理表与 AI Agent 之间的**业务语义鸿沟（Meaning Gap）**。依托 **MCP** 与 **Apache Ossie** 开放标准，该项目在真实企业数仓基准 **BEAVER（Setting 0，14.1%）** 与多轮交互基准 **BIRD-Interact（a-Interact，41.95%）** 双双登顶 **#1**。

| 维度 | 核心信息 |
| :--- | :--- |
| **核心仓库** | [https://github.com/NVIDIA/auto-ontology](https://github.com/NVIDIA/auto-ontology)（最新源码版本 `v1.4.0`，GitHub ~20.4k Stars） |
| **配套评测仓库** | [https://github.com/NVIDIA/auto-ontology-eval](https://github.com/NVIDIA/auto-ontology-eval)（`v0.1.0`，基于 NeMo Gym `0.7.0` 的双臂受控消融评测套件） |
| **开源协议** | Apache License 2.0（SPDX: `Apache-2.0`） |
| **核心技术栈** | Next.js + Better Auth + Prisma（网关/UI）、FastAPI + SQLAlchemy Core + `sqlglot[c]`（后端/编译）、PostgreSQL 17 + `pgvector`（`halfvec` HNSW）、FastMCP、NVIDIA NIM / OpenAI 兼容模型 |
| **开放生态与标准** | 原生支持 **Model Context Protocol (MCP)**、兼容 **Apache Ossie**（原 Open Semantic Interchange, OSI）双向导入导出、内置 3 套 **NVSkills Agent Skills** |
| **数据源覆盖** | 13 类引擎：PostgreSQL、Snowflake、Databricks、BigQuery、MySQL、Oracle、ClickHouse、Trino、Microsoft Fabric、Apache Kyuubi、HeavyDB、DuckDB、SQLite |
| **能力边界演进** | 结构化数据分析（Text-to-SQL）为主场景，`v1.4.0` 已扩展至**非结构化多轮对话语义记忆图谱（BEAM 评测）**与 **KumoRFM 关系型预测分析（PQL）** |

---

## 一、项目背景与核心痛点：为什么企业不敢相信 AI 查出的数据？

在企业级智能问数（Data Agent / Agentic Analytics）落地过程中，**“写得出语法合法的 SQL”与“算得出业务敢签字认可的指标”之间隔着巨大的鸿沟**。正如 Auto-Ontology 官方文档开篇所指出：*“更快算出的收入指标，如果数字是错的，就毫无价值（a revenue metric answered faster is worth nothing if the number is wrong）。”*

传统 Text-to-SQL 或扁平向量 RAG 方案在真实企业数据环境中普遍遭遇五大结构性失效：

1. **业务术语与口径歧义（Concept & Metric Ambiguity）**：“收入（Revenue）”究竟取订单表含税金额、发票明细表 `extendedprice` 汇总，还是扣除退货与折扣后的财务确认收入？“活跃客户”按登录计还是按完单计？仅凭字段名大模型只能盲猜。
2. **隐式关联与影子/归档表污染（Hidden Joins & Shadow Tables）**：企业数仓大量缺乏显式外键约束（FK），且充斥着迁移遗留表与归档备份表（如 `OLD_ROOMS` vs `NEW_ROOMS`、`Sales.Customers` vs `Sales.Customers_Archive`）。扁平 DDL 检索极易跨新旧表错误关联或漏掉多跳桥接表（Bridge Table）。
3. **静默的 Join 扇出放大陷阱（Join Fan-out Multiplication）**：主表（如 `invoices`）与明细表（如 `invoice_lines`）一对多连接后直接对主表金额执行 `SUM(invoice_total)`，SQL 执行不报任何语法错误，但算出的财务收入会被明细行数静默放大数倍。
4. **脏枚举值与空结果幻觉（Dirty Literals & Silent Empty Results）**：用户查 `"Pennsylvania"` 而库里存 `"PA"`，或字符串与整数类型错配导致返回 `0` 行；部分模型在探测到空结果后甚至硬编码提交 `SELECT NULL AS total` 蒙混过关。
5. **超大 Schema 上下文爆炸与不可审计（Context Bloat & Opacity）**：成百上千张宽表无法全量塞入 Prompt，且业务人员缺乏血缘链路、认证状态标记与确定性校验步骤来审计 AI 给出的结论。

### 1.1 Auto-Ontology 的核心设计哲学

NVIDIA Auto-Ontology 并未试图用大模型“一步到位取代”数据工程师，而是确立了三条清晰的工程边界：

- **“Auto” 只负责完成第一版草稿（First Draft），专家认证（Certification）不可或缺**：框架自动连接元数据、采样真实列值并挖掘历史 SQL 来生成初始本体图谱，把数据专家从繁琐的 YAML 手写冷启动中解放出来，专注于审核财务确认口径等物理表结构无法体现的业务判断。
- **六要素业务本体模型（Six-Question Ontology Model）**：将抽象的“本体”拆解为 Agent 回答业务问题必须查清的六个具体维度：

| 业务追问 | 本体要素 | Auto-Ontology 中的具体载体 |
| :--- | :--- | :--- |
| **它是什么意思？** | **Concept（概念）** | `Term`（业务术语，如 *Customer*、*Invoice Line*），含业务描述与同义词数组（`synonyms`） |
| **数据存在哪里？** | **Mapping（物理映射）** | `ColumnAttribute`（列属性），将业务概念精确绑定至底层物理库、表与字段 |
| **表与表如何连接？** | **Relationship（关系）** | `Semantic FK`（语义外键与桥接表路径）：融合显式声明外键与经真实数据 `JOIN` 验证的推断关系 |
| **指标该如何计算？** | **Metric（指标公式）** | `SQLAttribute`（挂在术语下的经审核可复用 SQL 计算表达式，如毛利率、桥接聚合，确保同口径复用） |
| **结果从何而来？** | **Lineage（血缘溯源）** | 术语/属性到底层表字段的映射链路 + 每次问答强制返回的执行 SQL、推理步骤与认证标记 |
| **我该信任它吗？** | **Certification（认证治理）** | 专家对名称、描述与公式执行认证标记（`certified`），配套无外键解耦的 Schema 漂移检测快照 |

- **用代码级确定性护栏替代脆弱的 Prompt 规则堆砌**：Auto-Ontology 的在线问数端**没有独立的意图分类器、没有独立的 LLM SQL Judge、也没有独立的修复小模型**，而是采用单策略 ReAct 循环，将防幻觉、防扇出放大、防空结果误判与防数字胡编全部下沉为确定性的 AST 与数据统计校验代码。

---

## 二、全景系统架构与技术栈拆解

### 2.1 微服务拓扑与严格的网络信任边界

Auto-Ontology 采用前后端职责分离的四服务 + 单一核心存储架构。其生产部署设计了一条非常明确的**网络信任边界（Trust Boundary）**：

```mermaid
flowchart LR
  subgraph Clients["客户端接入层"]
    UI["浏览器 Web UI"]
    Script["自动化脚本 (API Token)"]
    MCPC["MCP 客户端 (Cursor / Claude / 自研 Agent)"]
  end

  subgraph Edge["公网 / 客户端边缘层"]
    MCP["MCP Server: FastMCP 只读工具层 (:3003)"]
    FE["Web App / Auth / API 网关: Next.js + Better Auth + Prisma (:3000)"]
  end

  subgraph Private["私网受控区 (严禁直接对公网暴露)"]
    BE["Backend 服务: FastAPI + ReAct SQL Agent (:3001)"]
    ING["Ingestion 编译服务: FastAPI 采集与本体编译 (:3002)"]
    PG[("PostgreSQL 17 + pgvector (:5432)<br/>frontend / public / vdb 三大 Schema")]
  end

  subgraph External["外部数据源与基础设施"]
    SRC[("企业源数据库: 13 类连接器")]
    NIM["模型端点: NVIDIA NIM 或 OpenAI 兼容 API<br/>(REASONING / NON_REASONING / EMBED / RERANK)"]
    VAULT["HashiCorp Vault (可选: AppRole 凭据托管)"]
    KUMO["KumoRFM (可选: 关系图预测 NIM)"]
  end

  UI --> FE
  Script --> FE
  MCPC --> MCP
  MCP -- "HTTPS + OAuth 不透明令牌" --> FE
  FE -- "代理 /api/* 并注入 x-auto-ontology-user-id" --> BE
  FE -- "用户 / 会话 / OAuth 授权 / 设置" --> PG
  BE -- "触发采集 / 重置 / 本体编译" --> ING
  BE --> PG
  ING --> PG
  BE -- "只读执行验证 SQL" --> SRC
  ING -- "提取元数据 / 1000行采样探查" --> SRC
  BE --> NIM
  ING --> NIM
  BE -.-> VAULT
  ING -.-> VAULT
  BE -.-> KUMO
```

各组件在源码与容器编排中的具体分工如下：

| 服务组件 | 源码目录与核心技术栈 | 默认端口 | 核心职责与安全边界设计 |
| :--- | :--- | :---: | :--- |
| **Frontend & Gateway** | `frontend/`（Next.js、Better Auth、Prisma） | `3000` | **唯一公网 HTTP/SSE 与 OAuth 2.0 入口**；承载聊天、目录治理、本体图谱可视化 UI、RBAC 权限校验，通过请求头 `x-auto-ontology-user-id` 向后端转发已认证身份 |
| **Backend API & Agent** | `auto_ontology/server/` & `retrieval/`（FastAPI、Python 3.12+） | `3001` | 运行 ReAct 问数闭环、可回答性评估、目录与本体 CRUD、Apache Ossie 导入导出；**无独立密码学验签，无条件信任 `:3000` 转发的用户头，必须部署于私网** |
| **Ingestion & Compiler** | `auto_ontology/ingestion_service/` & `semantic/`（FastAPI） | `3002` | 执行定时（24h）/按需元数据采集、PII 扫描与两阶段语义本体编译；**自身无任何鉴权中间件，必须严密隔离在私网内部** |
| **MCP Server** | `mcp/auto_ontology_mcp/`（FastMCP） | `3003` | **零密钥无状态透传层**：不持有数据库密码、模型 Key 或静态服务 Token，仅将外部 Agent 的 OAuth Bearer Token 透传至 `:3000` 公共 API |
| **Postgres + pgvector** | `alembic/` & `auto_ontology/dal/`（PostgreSQL 17） | `5432` | 统一承载 `frontend`（Prisma 鉴权会话）、`public`（Alembic 管理的目录、本体与对话图谱）和 `vdb`（5 个隔离向量集合） |

### 2.2 四角色模型路由体系（Model Routing）

系统将大模型调用严格拆分为四个正交角色，默认对接 `build.nvidia.com` 上的 **NVIDIA NIM** 模型，同时全面兼容私有化部署 NIM 或任意支持 Structured Output 的 OpenAI 兼容端点（通过 `<ROLE>_ENDPOINT` / `<ROLE>_MODEL` / `<ROLE>_API_KEY` 独立覆盖）：

| 模型角色 | 开源默认配置（`nvapi-`） | 核心架构特征与职责分工 |
| :--- | :--- | :--- |
| **`REASONING`** | `nvidia/nemotron-3.5-lightning-30b-a3b` | **核心推理大脑**：采用 Mamba-2 + MoE + 选择性注意力混合架构（总参 30B，单 Token 仅激活 3B 参数 `A3B`），兼顾高吞吐与推理深度；负责本体编译、主外键推断、PII 疑难判定、`check_answerable` 实体抽取及在线 ReAct 问数主循环 |
| **`NON_REASONING`** | `nvidia/nemotron-3.5-lightning-30b-a3b` | **轻量快速任务**：负责多轮对话指代消解改写（取最近 5 轮已完结问答）、执行后自然语言答案合成、图表规划以及 KumoRFM 的 PQL 语句生成 |
| **`EMBED`** | `nvidia/nemotron-3.5-embed-1b` | **统一向量表征**：默认 2,048 维（可通过 `EMBED_DIMENSIONS` 调整至最高 4,000 维），将物理表/列、业务术语、SQL 属性、自定义分析与对话节点编码至 `pgvector` |
| **`RERANK`** | `nvidia/nemotron-3.5-rerank-8b` | **编译期专用重排器**：**仅在本体编译阶段**用于判定多对多桥接表（Bridge Table）生成的衍生 SQL 属性应归属哪个目标业务术语，**在线问数路径完全不调用 Reranker**，从而消除了每次检索的重排延迟 |

### 2.3 13 类数据源连接器与混合两级 PII 防护

在 `auto_ontology/connectors/` 中，系统注册了 **13 类异构数据引擎连接器**，支持按 Schema 白名单及区分大小写的 `table_allow_regex` / `table_deny_regex`（拒绝优先）限定采集范围，并在查询历史（`get_queries`）采集上针对不同云数仓的计费与性能特征做了精细适配：

- **原生支持查询历史挖掘的引擎**：
  - **Snowflake**：读取 `TABLE(INFORMATION_SCHEMA.QUERY_HISTORY(...))`。
  - **Google BigQuery**：仅在显式配置 `location` 且服务账号具备 `bigquery.jobs.listAll` 时拉取 `INFORMATION_SCHEMA.JOBS_BY_PROJECT`（上限 10,000 条 SELECT），且**所有查询作业硬性施加 40 GiB `maximum_bytes_billed` 计费熔断保护**。
  - **ClickHouse**：读取 `system.query_log`（若集群未开启则优雅降级为空）。
  - **Microsoft Fabric**：默认关闭，显式开启 `include_query_history=true` 且具备 Workspace Contributor+ 权限时读取 `queryinsights.exec_requests_history`；SQL 方言自动将 `LIMIT` 改写为 `TOP` / `OFFSET FETCH`。
  - **PostgreSQL**：基于 `pg_stat_activity` 提取近期活动查询；**DuckDB** 支持加载本地基准目录中的示例查询 CSV。
- **显式禁用或无持久化日志的引擎**：**Databricks**（源码明确注释扫描 `system.query.history` 属于昂贵的全工作区读取，故显式返回空）、**Trino**、**Apache Kyuubi**、**HeavyDB**、**Oracle**（采用 `python-oracledb` Thin 模式读取 `ALL_*` 视图，无需 DBA 权限，TCPS 模式强制证书校验）、**MySQL** 与 **SQLite**。
- **HashiCorp Vault 凭据托管（`connectors/vault.py`）**：当 `VAULT_ADDR`、`VAULT_NAMESPACE`、`VAULT_ROLE_ID`、`VAULT_SECRET_ID` 四项环境变量同时齐备时自动激活 AppRole 登录与 KV v1 读写，此时 Postgres `catalog_database.connection` 字段恒置为 `NULL`，确保数据库内零明文连接串落盘。
- **两级混合 PII 检测与属性传播（`auto_ontology/pii_detection/`）**：
  1. **Tier 1 全标识符锚定正则规则（`rules.py`）**：对规范化后的完整列名做锚定匹配（故意拒绝子串模糊匹配，避免将 `no_email`、`email_address_hash` 或 `username` 误判为个人隐私姓名），高置信度命中直接返回，零 LLM 开销。
  2. **Tier 2 保守策略 LLM 兜底（`detector.py`）**：规则无法决断的列由 6 线程并发调用 `REASONING` 模型输出严格 Pydantic 结构，System Prompt 强制执行**保守不确定性原则**——*“只要上下文不足或无法确认，一律归类为 `'pii'` 而非 `'review'`”*。
  3. **样本脱敏与本体级联传播（`service.py:propagate_pii_to_attributes`）**：命中列自动打上全局 `"PII"` 标签，在采样、Prompt 拼装、向量嵌入与 `check_answerable` 常量匹配中全链路剔除样本值；语义编译完成后，任何绑定了 PII 物理列的 `ColumnAttribute` 以及引用了 PII 列的 `SqlAttribute` 均会自动继承 `"PII"` 标签（若后续修改 SQL 表达式移除了所有 PII 列引用，自动传播标签随之清除）。

---

## 三、底层存储模型：SQLAlchemy Core + `pgvector` (`halfvec` HNSW) 工程精粹

`auto_ontology/dal/schema.py`（逾 2,100 行）是整个后端的数据模型单一事实源，其中蕴含了多项极具实战价值的数据库工程设计：

### 3.1 核心 Schema 设计不变量

1. **纯 SQLAlchemy Core（彻底弃用 ORM）**：所有读写均通过显式 Core 查询构建，杜绝隐式延迟加载（Lazy-loading）在并发线程与异步事件循环中的连接泄漏。
2. **不透明文本 UUID 主键（Opaque Text UUID）**：主键统一采用 `Text` 类型配合服务端默认 `(gen_random_uuid())::text`，而非原生 `uuid` 类型——既避免了非法 URL 参数触发 Postgres `22P02` 类型转型异常，又能与 `pgvector` 文档键及外部导入 ID（`imported_id`）无缝对齐。
3. **严格的包含与关联表命名契约**：实体表名称**绝不包含双下划线 `__`**（层级从属关系如 `Database -> Schema -> Table -> Column` 直接通过 `ON DELETE CASCADE` 外键表达，删除数据源可单条语句级联清理）；多对多或图边关联表**严格只包含一个 `__`** 分隔符（如 `table__term`、`column__has_attribute`、`column__semantic_fk`）。
4. **全局 `pg_trgm` 三元组加速**：对全部 10 张可检索核心表的 `name` 与 `description` 建立 `GIN (gin_trgm_ops)` 索引，使 `ILIKE '%keyword%'` 子串检索走索引扫描而非全表顺序扫描。

### 3.2 物理目录层、语义本体层与解耦式漂移快照

- **物理列与语义外键的关键区分**：物理列通过 `column__has_attribute` 表示“该列**是**某业务属性的一个实例”，而外键列本身**不生成** `ColumnAttribute`，而是通过 `column__semantic_fk` 指向目标表主键对应的 `ColumnAttribute`，并在边上完整记录推断方法（`method` $\in$ `{'declared', 'llm_pick', 'value_confirmed', 'value_match', 'meaning_judged', 'extension_key'}`）、值包含率（`containment`）、向量距离（`vector_distance`）、实测连接标记（`join_verified`）以及是否参与默认路径（`use_in_join_paths`）。
- **解耦式 Schema 漂移审查快照（`column_attribute_review` & `sql_attribute_review`）**：这是解决“数仓表结构变更悄悄破坏已认证业务指标”的点睛之笔。当专家在 UI/API 中认证某个属性或 SQL 指标时，系统将其绑定的库名、表名、列名、数据类型以及经 `sqlglot` 规范化后的 SQL SHA-256 哈希（`expression_hash`）快照写入独立的 `*_review` 表。**这两张审查表故意不与 `catalog_*` 建立任何外键约束**：一旦后续数仓重新采集时底层物理列被删或类型变更，审查记录不会随 `CASCADE` 静默消失，而是持久保留并将 `incompatible` 置为 `True`，在 UI 与问数引擎中精准告警“已认证定义发生底层 Schema 漂移”。
- **时序对话知识图谱模型（`conversation_*`，`schema.py:L427–898`）**：为支撑非结构化多轮对话本体化，设计了分层摘要表 `conversation_digest`（`level` $0..n$ 跨度笔记）、GIN 索引节点表 `conversation_node`（涵盖 `object | fact | preference | event | state | target | proposed | request` 七类节点及发生时间 `occurred_on`）以及有向语义边表 `conversation_edge`（内置 `supersedes | contradicts | precedes | refines | unrelated` 闭合演进关系，可表达“新决议覆盖旧口径”或“前后陈述矛盾”）。

### 3.3 `pgvector` 五集合隔离与 `halfvec(2048)` HNSW 索引突破

在 `auto_ontology/vdb/postgres.py` 中，向量存储针对高维 Embedding 与大规模写入做了两项关键底层优化：

1. **五大集合严格物理隔离（`vdb` Schema）**：分别建立 `data_objects_layer`（物理表/列）、`semantic_layer`（术语/属性/指标）、`conversation`（原始对话轮次）、`conversation_semantic`（编译后的对话语义节点）和 `1hop_pathes` 五张独立向量表，防止高频增长的聊天记录在 Top-$k$ 近邻搜索中淹没低频但关键的核心表与指标节点，并通过提升列 `database_name VARCHAR(100)` 与 `label VARCHAR(100)` 支持库级隔离过滤与快速按库清理。
2. **`halfvec` 突破 2,000 维 HNSW 上限 + `COPY` 零死锁批量写入**：标准 `pgvector` 的 `vector` 类型限制 HNSW 索引最高仅支持 2,000 维，导致 NVIDIA 默认的 **2,048 维** Embedding 无法建索引而退化为全表顺序扫描。`_create_vector_index` 显式执行 `ALTER TABLE ... ALTER COLUMN embedding TYPE halfvec(<vector_size>)` 并构建 `halfvec_cosine_ops` HNSW 索引（最高支持 4,000 维），**在 5.12 万行规模下将单次近邻检索延迟从 `175ms` 骤降至 `0.36ms`（提速近 486 倍）**。同时，批量写入绕过 LangChain 逐行 `INSERT`，先通过 PostgreSQL `COPY ... FROM STDIN` 流式灌入 `ON COMMIT DROP` 临时表，再按确定性 UUIDv5 `ORDER BY langchain_id` 执行 `ON CONFLICT DO UPDATE`，彻底消除了并发编译时的行锁死锁。

---

## 四、两阶段自动本体编译引擎（Two-Pass Semantic Compilation）源码剖析

语义编译由 `auto_ontology/semantic/compile.py:run_semantic_compilation` 驱动，全局通过信号量限制最多 `SEMANTIC_LLM_MAX_INFLIGHT = 6` 个并发模型请求。其核心流水线严格区分为**单表局部探查（Pass 1）**与**跨表全局图对齐（Pass 2）**两个阶段：

```mermaid
flowchart TD
  subgraph Ingest["前置阶段: Catalog Ingest (ingest.py)"]
    I1["SQL: 提取库/表/列/主键/显式外键/视图/查询历史"] --> I2["规则 + LLM: 两级混合 PII 识别 (可选)"] --> I3["EMBED: 写入 vdb.data_objects_layer"]
  end

  subgraph Pass1["Pass 1: 单表并发探查与概念抽取 (visit_enter.py, 3 Workers + 顺序提交队列)"]
    P1["SQL 数据画像: 1000行采样 + 3次超时熔断<br/>distinct_ratio>=0.95 唯一性 + 500列批量全表空列清扫"] --> P2["规则: 全样本 strptime 严格日期格式推断"]
    P2 --> P3["REASONING LLM: 识别隐式主外键候选、桥接表与无用列"]
    P3 --> P4["REASONING LLM + EMBED: 生成列描述、抽取业务 Term 与同义词<br/>写入 vdb.semantic_layer"]
  end

  subgraph Pass2["Pass 2: 跨表全局关系消歧与指标挖掘 (compile.py)"]
    X1["规则 + LLM: 双层影子表隔离<br/>1) 前缀家族 resolve_term_families<br/>2) 归档/扩展表主键降级 resolve_extension_tables"] --> X2["EMBED + 值包含度 + 统计巧合守卫 + 实测 SQL JOIN:<br/>语义外键推断 resolve_semantic_fks 与默认路径消歧"]
    X2 --> X3["LLM + EMBED: 未匹配外键列兜底挂载至所属表 Term"]
    X3 --> X4["sqlglot[c] + LLM: 从查询历史挖掘高频衍生表达式生成 SQLAttribute"]
    X4 --> X5["LLM + RERANK (8B): 为桥接表生成多表关联 SQLAttribute 并重排裁决归属 Term"]
    X5 --> X6["LLM: 融合关联两端与家族上下文批量生成 <=30 词精准属性描述"]
  end

  Ingest --> Pass1 --> Pass2
```

### 4.1 Pass 1：单表探查与容错采样工程（`visit_enter.py` & `pipeline.py`）

- **并发提取与确定性顺序落库（`_OrderedCommitQueue`）**：仅选取尚未关联 `Term` 的增量表（`fetch_all_tables_without_term`），由 3 个工作线程并发执行耗时的数据探查与 LLM 抽取，但通过 `_OrderedCommitQueue` 按确定性表序串行提交数据库事务；单表异常会被捕获并在全部存活表跑完 Pass 2 后才汇总抛出，绝不因一张坏表阻断整库编译。
- **防拖死采样熔断器（`_SamplingCircuitBreaker`）**：每表默认采样 `1,000` 行（120 秒超时）。若连续 `3` 张表发生采样超时（如离线数仓不可达），熔断器立即自动切断本轮后续所有表的数仓采样查询，防止 1,000 张表逐一卡死 120 秒。
- **精细化数据画像策略**：
  - **容错唯一键判定**：采样非空值去重率 `distinct_ratio >= 0.95` 即在编译期标记 `is_unique = True`（容忍 5% 脏数据以保留自然业务键供关系发现，而下游严格的扇出校验则要求 `distinct_ratio == 1.0`）。
  - **全表空列二次核验（`_count_empty_columns`）**：前 1,000 行全为 `NULL` 的列未必全表为空，系统会按每批最多 `500` 列拼装单条 `SELECT COUNT(*), COUNT(col1), ...` 扫表确认；确认全表无值的列记为空列表 `sample_values = []`，供问数阶段明确告知 Agent“该列无任何存储值”。
  - **零误报日期格式推断（`date_format.py`）**：抽取最多 200 个非空字符串样本，用 `datetime.strptime` 逐一验证候选格式集；**唯有成功解析 100% 样本的格式**才会写入 `catalog_column.format`（如 `'YYMMDD'`），彻底杜绝正则表达式在 `13/07/2011` 或混合脏数据上的猜测误报。
  - **单表单术语原则（`term_extractor.py`）**：强约束每张普通物理表优先映射为 **1 个核心业务 `Term`**（仅纯多对多桥接表允许至多 2 个），标记为 `is_not_useful` 的垃圾列保留物理目录描述但不生成任何语义属性与语义外键；若 LLM 命名失败则写入 `generation_status = 'fallback'` 占位术语并记录日志。

### 4.2 Pass 2：跨表图对齐中的三大硬核算法

#### （1）双层重复表、迁移表与归档表隔离（`term_families.py` + `extension_tables.py`）
真实企业库常把新旧两套表放在同一 Schema 下。Auto-Ontology 设计了双层隔离网阻止外键“跨代乱连”：
- **前缀家族隔离（`resolve_term_families`）**：针对 `OLD_ROOMS`/`OLD_BUILDING` 与 `NEW_ROOMS`/`NEW_BUILDING` 这类成套前缀副本，按四步判定：① 寻找去前缀后镜像存在的关联边（Mirrored Edges）；② 配对去前缀同名且列名 Jaccard 相似度 $\ge 0.8$（镜像边端点放宽至 $\ge 0.5$）的双胞胎表（Twins）；③ 要求 `twins + mirrored_edges >= 3` 才确认家族成立（防止偶发重名误判）；④ 仅沿同前缀节点做传递闭包扩展（避免 `DIM_DATE` 等公共维表把全库传染进同一家族）。在外键推断时，`_FamilyIndex.crosses` 严禁源表指向兄弟家族中已存在同名基表的副本，但允许正常指向家族外的公共维表。
- **无前缀归档/扩展表主键降级（`resolve_extension_tables`）**：针对 `Cities` 与 `Cities_Archive`、`orders` 与 `orders_clean` 这类共享主键的单表副本，由 LLM 裁决出权威主表（Canonical Parent）后调用 `demote_extension_key`——**剥夺归档/副本表自身的主键 `ColumnAttribute`**，改为给它挂一条指向权威主表主键属性的 `SEMANTIC_FK (method='extension_key')`。如此一来，全库所有其他外键在图结构上只能汇聚到权威主表，从根源上切断了误连归档表的可能。

#### （2）语义外键推断与“稠密小整数统计巧合守卫”（`semantic_fk.py`）
对于未声明物理外键的列，系统结合 `vdb.semantic_layer` 向量召回、列值包含度检验（要求归一化后至少匹配 3 个有效非标签值）与 LLM 语义裁决，并专门攻克了外键自动发现领域最棘手的难题——**稠密小整数巧合碰撞**（例如状态码 `1..10` 必然 100% 落在任何自增主键 `1..10000` 内部）：
- **统计巧合守卫（`_passes_coincidence_guard`）**：当源列与目标列名不共享任何有效业务词根时，自动触发两道统计检验：
  1. **稠密键覆盖率检测（`_dense_key_share`）**：查询源列极值 `[MIN(fk), MAX(fk)]` 及目标键落在该区间内的去重数；若目标键填满了该整数区间的 **$\ge 90\%$**，说明任何同区间随机整数都会碰巧命中，值重叠证据直接判为无效。
  2. **偏移与诱饵显著性检验（`_beats_chance`）**：对源列数值施加 `±1..±5` 位移或随机抽取 3 个相近中位长度的诱饵列做对照测试，要求真实值包含率必须达到随机碰撞基线的 **`3.0` 倍（`_CHANCE_FACTOR = 3.0`）** 以上；未通过统计守卫的候选必须退回纯语义深度审查（`method='meaning_judged'`）。
- **真实数仓 `JOIN` 探针一票否决（`_join_returns_rows`）**：在数据源在线时，落库前会实测执行一条轻量 SQL `JOIN` 探针（必要时两侧 `CAST AS TEXT` 重试）。**一旦查询正常执行但返回 `0` 行，该推断外键被立即丢弃**——因此 `column__semantic_fk.join_verified` 字段在库中永远只有 `TRUE` 或 `NULL`（离线未测），绝不存在无效虚边。
- **多外键默认路径消歧（`select_semantic_fk_join_defaults`）**：当两张表之间存在多条外键（如订单表的 `billing_city_id` 与 `delivery_city_id` 均指向城市表），自动选定一条主路径置 `use_in_join_paths = True`，其余置 `False`，防止自动寻路产生笛卡尔积式的双重连接。

#### （3）桥接表 `RERANK` 归属与 `sqlglot[c]` 查询历史指标挖掘
- **桥接表消隐与属性化（`bridge_tables.py`）**：纯外键构成的多对多桥接表不单独暴露冗余业务术语，而是由 LLM 生成跨桥接表的可复用关联 SQL 表达式（`SqlAttribute`, `source='bridgeTable'`）；当桥接表连接了 $\ge 2$ 个目标业务术语时，调用 **`nvidia/nemotron-3.5-rerank-8b`** 计算生成的指标描述与各目标术语的语义匹配分，将指标挂载至得分最高的宿主术语名下。
- **C 加速 AST 历史指标挖掘（`sql_attribute_suggester.py`）**：利用 mypyc 编译加速约 1.8 倍的 `sqlglot[c]` 解析 `sql_query` 历史库，剥离裸字段引用与纯外键等值条件，提取高频聚合、`CASE WHEN` 口径与算术派生表达式，补全显式 Schema 限定并包装为可执行 `SELECT` 验证语法后，交由 LLM 筛选出真正的业务 KPI 写入 `sql_attribute (source='sql')`。

---

## 五、零前置 Schema 的 ReAct 问数闭环与四大确定性护栏

在线问数引擎位于 `auto_ontology/retrieval/text_to_sql/react/`。其核心循环 `loop.py:run_episode` 使用**纯 Python 原生循环**编写（刻意不依赖黑盒图编排框架），使得**线上生产推理轨迹与强化学习（RL / NeMo Gym）训练轨迹实现字节级完全一致**。

### 5.1 极简 Prompt 原则与零前置 Schema 启动

启动问数时，`REASONING` 模型在初始上下文中**拿不到任何一张数据库表结构（Zero Upfront Schema）**，System Prompt（`react/prompts.py`）仅保留两条静态代码无法从单条 SQL 推断的约定（① `SELECT` 输出列从左到右顺序与提问一致；② 仅在问题要求时使用聚合、`GROUP BY` 或 `LIMIT`，不画蛇添足附加 ID 列）以及优先采用 `[certified]` 认证公式的指令。源码注释一针见血地解释了原因：
> *“关于 SQL 该长什么样的规则应当写在代码检查里（`run_sql` 和 `submit`），而不是塞进 Writer Prompt：每次实测表明，在生成 Prompt 里堆砌规则块都会导致准确率下降。”*

```mermaid
flowchart TD
  Q["用户提问 (经 NON_REASONING 完成多轮指代改写)"] --> Loop{"REASONING 模型<br/>(初始零 Schema, 预算 <=24 次工具调用)"}

  Loop -- "1. 发现上下文" --> Ret["retrieve (零 LLM 调用)<br/>pgvector语义 + 未覆盖物理回退 + pg_trgm标识符<br/>+ find_join_path 图寻路 + SIMILAR 双胞胎表行数探测"]
  Ret -- "写入 ctx.shown_tables" --> Loop

  Loop -- "2. 探查列值 / 试跑草稿 (<=10次)" --> RunSQL["run_sql 确定性门禁<br/>1) sqlglot 只读 AST 与危险函数拦截<br/>2) 目录表列存在性校验 + difflib 拼写建议<br/>3) Not-in-View 未检索表盲猜拦截<br/>4) Fan-out 扇出风险提示"]
  RunSQL -- "最多返回 100 行 (超长可调 grep)" --> Loop

  Loop -- "3. 提交最终答案" --> Sub{"submit 终审护栏"}
  Sub -- "拦截 1: 语法/目录/未检索表报错" --> Loop
  Sub -- "拦截 2: Fan-out 证明连接放大聚合值 (打回1次)" --> Loop
  Sub -- "拦截 3: 空结果三级谓词探针诊断 / SELECT NULL 快照反作弊 (打回1次)" --> Loop

  Sub -- "全部通过 (或信息类问题无 SQL)" --> Synth["可选: NON_REASONING 答案合成<br/>+ 窄口径数字溯源校验 (失败则确定性降级)"]
  Synth --> Out["输出: 业务回答 + 可审计 SQL + 数据行 + 图表"]

  Loop -. "预测类问题 (开启 KumoRFM 时)" .-> Pred["predict: DuckDB 预过滤 + PQL 生成 + KumoRFM 推理"]
  Pred --> Out
```

### 5.2 `retrieve` 工具的五路确定性混合召回（零 LLM 开销）

单次 `retrieve(query, kinds, purpose)` 调用在毫秒级融合五路确定性信号（单次最多引入 6 张新表、每表最多展示 25 个核心列，总观测字符上限 8,000）：

1. **本体向量检索（`_meaning_hits`）**：在 `vdb.semantic_layer` 按类型配额检索 `Term (k=8)`、`ColumnAttribute (k=15)`、`SQLAttribute (k=3)` 与 `CustomAnalysis (k=3)`。
2. **未覆盖物理对象回退检索（`_uncovered_physical_hits`）**：由于外键列不设 `ColumnAttribute`、纯桥接表不设 `Term`，系统同步检索 `vdb.data_objects_layer` 并在排序后过滤掉已被本体覆盖的对象，确保隐藏连接表与外键绝不漏召回。
3. **四级标识符与引号子串精确检索（`_name_hits`）**：基于 `pg_trgm` 依次匹配分词、反引号/双引号包裹的精确物理名、含下划线/连字符/大写驼峰的编码词（如 `CDSCode`、`T-BIL`），并在首轮自动提取原问题与补充说明中的所有引号标识符。
4. **图最短连接路径注入（`find_join_path`）**：自动计算新召回表与本轮已见表之间的语义外键连接路径，按目标数据库方言自动补齐异构类型转换 `CAST(col AS TEXT)`、空白清理 `TRIM(col)`，并对未经实测数据确认的推断边显式追加 `/* unverified */` 注释警示模型先用 `run_sql` 验证。
5. **近似双胞胎表实时行数探测（`siblings.py`，默认开启）**：当召回表在库内存在列名高度重叠的近似副本表（共享列 $\ge 3$，且 Jaccard $\ge 0.5$ 或宽度比 $\le 2.0$ 下的包含率 $\ge 0.8$），系统当场并发执行最多 4 条 `SELECT COUNT(*)`（5 秒超时，会话内缓存），在观测结果中直接打出对比告警：
   `SIMILAR sales.customers (663 rows) ~ sales.customers_archive (412 rows): 18 shared columns; only customers_archive has valid_to...`
   帮助模型一眼识破空表、测试表或历史归档表。

所有召回内容按 **`[certified]` 已认证指标公式 $\to$ 新物理表结构 $\to$ JOIN 推荐路径 $\to$ SIMILAR 近似表告警 $\to$ 未认证公式 $\to$ 已见表回顾** 的严格优先级裁剪拼装。

### 5.3 四大代码级确定性护栏（Deterministic Guardrails）深度拆解

#### 护栏一：只读 AST 门禁、目录防幻觉与“受控视野”强约束（`react/run_sql.py`）
- **AST 级只读与副作用封锁**：通过 `sqlglot` 解析完整语法树，仅放行单条 `SELECT` / `WITH ... SELECT`，递归拦截任何写节点（含 Postgres 数据修改 CTE、`SELECT INTO`、`FOR UPDATE/SHARE` 锁）以及序列修改、配置篡改、`dblink`、大对象 `lo_*` 等危险系统函数，并与数据库连接层的只读事务和语句超时形成纵深防御。
- **表列幻觉纠错（`find_unknown_names`）**：核对物理目录（自动识别 CTE 派生名、子查询别名与 BigQuery 分片通配表 `events_*`）；遇到不存在的列名时，通过 `difflib.get_close_matches` 直接在报错中给出最接近的 3 个真实列名建议（`Unknown column: t.revnue (did you mean: revenue, rev_id?)`）。
- **检索视野强约束（`tables_not_shown` / `Not in view`）**：即使模型凭借预训练记忆“猜对”了库中真实存在的某张物理表名，只要该表在本轮会话中尚未被 `retrieve` 显式展示进 `ctx.shown_tables`，`run_sql` 与 `submit` 也会直接拒绝执行（`Not in view: sales.orders. Retrieve it before using it.`），强制模型先通过本体层阅读该表的 `[certified]` 口径、分区列要求与双胞胎表风险。

#### 护栏二：基于基数证明的 Join 扇出放大拦截（`react/fanout.py`，默认开启）
该护栏遵循严格的**零猜测证明原则（Zero-Guess Proof Rule）**——仅拦截编译期采样画像能够 100% 证明必然发生行倍增的聚合错误：
- 利用 `sqlglot.optimizer.scope.traverse_scope` 独立检查每一个 `SELECT` 作用域（因此已在 CTE 内预聚合的子查询不会误报）。
- 当检测到非窗口、非 `DISTINCT`、非 `COUNT(*)` 的行累加聚合（`SUM`、`AVG`、`COUNT(col)`，且智能排除仅作为 `CASE WHEN` 分支判断条件而不参与被累加值的列），同时当前作用域连接了另一张未参与该度量但连接键在编译画像中已被证实存在重复值（`distinct_ratio < 1.0`）的物理明细表，且既未被 `GROUP BY` 唯一键消解、也未被常量或标量子查询钉死为单行时：
  - 在 `run_sql` 阶段附加非阻塞警告；
  - 在 `submit` 阶段**硬性打回一次**，指导模型先在 CTE/子查询中按连接键对明细表预聚合，若业务确实需要按明细行加权则允许原样二次提交放行。

#### 护栏三：空结果三级谓词探针与常量 `NULL` 快照反作弊（`empty_result.py` & `replayable.py`，默认开启）
- **空结果三级自动诊断（`empty_result_rejection`）**：当 `submit` 的带过滤条件查询返回 `0` 行，或无分组聚合返回全 `NULL` / `COUNT = 0` 时，系统自动从 `WHERE`/`HAVING` 拆解出最多 **4 个单表字面量过滤谓词**，在超时预算内最多执行 12 条轻量探针查询：
  1. **Stage 1（单条件独立测试）**：执行 `SELECT 1 FROM <table> WHERE <predicate> LIMIT 1`；若单条件有数据，精准告知模型“该条件单独成立，数据是在多条件交集或表连接处丢失的”。
  2. **Stage 2（大小写/空白/类型归一化救援）**：若等值条件返回 0 行，自动执行 `LOWER(TRIM(CAST(col AS TEXT))) IN (...)` 探测大小写、首尾空格或整型/字符串错配。
  3. **Stage 3（真实值域与枚举回显）**：对范围谓词返回真实 `[MIN(col), MAX(col)]`，对等值/模糊谓词返回至多 10 个真实 `DISTINCT` 存储值，并在检测到引号类型错配时直接提示去引号或加引号。
  *（注：若所有单条件探针本身均合法或无单条件失配，全 `0` 聚合会被立即放行，不浪费轮次。）*
- **不可重放快照反作弊（`replayable.py`）**：不少推理模型在用 `run_sql` 试探发现目标表无匹配行后，会在 `submit` 时偷懒提交 `SELECT CAST(NULL AS INTEGER) AS total` 甚至 `SELECT NULL FROM sales.orders LIMIT 1`。这类 SQL 虽然当下返回的结果集与真实聚合一致，但**未实质读取任何物理列**，一旦日后库表写入新数据便无法动态重算。`_Reader.scope_reads` 深度遍历 `sqlglot` 作用域图，只要本轮曾出现过空探针（`saw_empty_source_probe`）且最终提交的 SQL 未实质读取任何物理列数据（`reads_data == False`），立即打回一次并要求提交真实的 `SUM`/`COUNT` 查询；若二次坚持提交，则强制打上 `snapshot = True` 并在回答与假设中公开披露“该结果仅为当前时刻的数据快照观察”。

#### 护栏四：执行后答案合成与窄口径数字溯源校验（`answer_synthesis.py` & `answer_numbers.py`，可选开启）
开启 `TEXT_TO_SQL_REACT_ANSWER_SYNTHESIS=true` 后，系统**彻底物理隔离模型在 SQL 执行前预写的草稿文本**，仅将最终真实执行结果行（24,000 字符以内完整结果）与已认证元数据交给 `NON_REASONING` 模型撰写业务答复，并运行确定性数字核查器 `contradicted_numbers`：
- 自动提取正文中的所有数值（支持货币符号、千分位、`%`、`K/M/B/bn` 量级），豁免年份、Top-$N$ 排名词、问题/SQL 自带字面量与小整数后，与结果集原始单元格及其**自动派生值集合**（总行数、单列求和、50 行内同行跨列比率与差值、列占比、12 行内同列行间差值与涨跌幅）比对。
- 一旦发现执行前未验证假设数字泄漏，或正文数字与结果集完全矛盾，自动指明违规数字打回重写 1 次；若仍矛盾，立即触发确定性兜底（直接输出最多 10 行 `col = val` 键值对），确保交付给业务方的财务与经营数字零幻觉。

### 5.4 可回答性预检、KumoRFM 预测与多源对话记忆

- **`check_answerable` 可回答性预检（`retrieval/entity_coverage/`）**：供外部 Agent 在发起昂贵 SQL 循环前低成本评估问题覆盖度（得分 $\in [0.0, 1.0]$）。先用 `REASONING` 模型提取必选业务实体词（失败即 Fail-closed 抛错，绝不伪造满分），在向量检索阈值匹配之外，专门设计了**采样常量值精确救援（`_value_covered_entities`）**：像具体商品名 `"USB food flash drive - sushi roll"` 属于列内存储值而非 Schema 概念名，向量距离往往超阈值，系统会自动核对召回属性的采样值完成精确覆盖确认。例如查询不含广告数据的销售库“某商品的广告投放回报率（ROAS）”，接口精准返回 `coverage: 0.5` 并指出缺失 `"ad spend"` 概念，引导 Agent 主动向用户澄清而非硬凑错误 SQL。
- **KumoRFM 关系图预测（`react/predict.py` & `retrieval/kumo/`）**：显式开启 `kumo_prediction_enabled` 后，Agent 先通过 `retrieve` 圈定子图，再由确定性时间锚点门禁（`_prediction_origins`）校验预测基准日以阻断未来数据穿越泄漏，随后结合内存 DuckDB 镜像预过滤实体 ID 并生成 **PQL（Predictive Query Language）** 交由外部 KumoRFM 服务完成流失预测或销量预测。
- **多源对话语义记忆（`auto_ontology/conversations/`）**：`v1.4.0` 已完整落地 Slack、聊天导出与应用会话的摄取与语义图编译流水线（抽取事实/偏好/决议节点、归并主题、分层摘要），统一通过 `retrieve(purpose="conversation")` 及 `read_turn` / `outline_conversations` / `read_session_notes` 工具暴露，并内置 **`TEXT_TO_SQL_REACT_CITATIONS_READ` 先读后引校验**（禁止模型引用本轮未实际读取过的历史对话轮次）。

---

## 六、企业级安全治理、MCP 生态与 Apache Ossie 开放互通

### 6.1 OAuth 2.0 零配置授权网关与无状态 MCP 服务

Auto-Ontology 在企业权限管控上避免了业界常见的“给 MCP Server 配一把超级管理员数据库密钥”的反模式：

- **Next.js 原生充当 OAuth 2.0 授权服务器（`frontend/auth/auth.ts`）**：基于 `@better-auth/mcp` 在 `/.well-known/oauth-authorization-server` 暴露 RFC 8414 元数据并支持 RFC 7591 动态客户端注册。开发者在 Cursor 或 Claude Desktop 中仅需填入 `http://localhost:3003/mcp`，无需预注册 Client ID/Secret，客户端会自动拉起浏览器完成 SSO/账号登录。
- **不透明令牌（Opaque Token）与实时权限联动**：显式禁用无状态签发 JWT（`disableJwtPlugin: true`），所有令牌不透明落库，且每次工具调用通过 `oauth2UserInfo` 验票并**实时回查 `prisma.user` 的最新 `role`（`admin` / `viewer`）与 `banned` 状态**——管理员一旦封禁某员工或降权，其关联的所有 Agent 会话在下一秒立即生效。
- **防请求头走私与精选 9 工具只读暴露（`mcp/auto_ontology_mcp/`）**：`CallerAuth` 转发前强制剥离外部传入的 `x-api-key` 与 `authorization` 头，防止恶意调用者利用网关认证优先级实施身份走私。从后端 87 个 OpenAPI 接口中，MCP Server **仅精选暴露 9 个只读工具**（`check_readiness`、`check_answerable`、`ask_question`、`search_terms`、`get_term`、`get_term_columns`、`get_term_sql_attributes`、`get_sql_attribute`、`describe_table`），**刻意不提供任何罗列原始库、表、字段的目录浏览工具**，从协议层倒逼所有外部 Agent 必须经由治理后的业务术语层理解数据。此外，系统还支持**无推理模型（Embedding-only）MCP 模式**——仅开启 `EMBED` 与导入的 YAML 本体，由外部 Claude Code / Codex / Cursor 自行利用上述术语工具推理写 SQL。

### 6.2 Apache Ossie 开放语义标准互通与三套官方 Agent Skills

- **Apache Ossie（Incubating，原 OSI）双向转换（`server/model_interchange/` & `dal/model_interchange.py`）**：集成官方转换包 `apache-ossie-nvidia-auto-ontology`，支持导出单文件 `semantic_model.yaml` 或包含 `("semantic_model.yaml", "ontology.yaml", "mapping.yaml")` 的三文件 `.zip` 包。导入阶段通过 **PostgreSQL 会话级咨询锁 `0x414F494D` (`"AOIM")`** 串行保护跨进程写入与向量重嵌入，采用 `id OR imported_id` 双列身份匹配实现跨环境多次迁移，并在写入前执行全量预检（`_preflight_import`），对重复 ID、路径层级错位（`identity_path_mismatch`）或自然键冲突全量回滚并返回结构化 `409 model_import_conflict` 诊断；即便在 `replace=true` 覆盖模式下，已被人工认证的术语名称（`name_certified = True`）依然受锁保护不被覆写。
- **三套官方 NVSkills（`AGENTS.md` & `skills/`）**：随仓维护并同步至 `github.com/nvidia/skills` 的三套经 `nv-skills-ci[bot]` 签名认证的技能包——`nvidia-ontology-setup`（Helm/Compose 部署与就绪验证）、`nvidia-ontology-management`（建模、认证、Ossie 导入导出与发布回滚）以及 `nvidia-ontology-query`（MCP 优先检索与结果核验），严格遵循“只编码工作流顺序与避坑指南，绝不重复粘贴 OpenAPI 或工具表”的单一事实源原则。

---

## 七、配套评测体系 `auto-ontology-eval` 与公开榜单实证

为科学量化“引入语义本体到底给同一模型带来了多少净增益”，NVIDIA 同步开源了专用评测仓库 `NVIDIA/auto-ontology-eval`（`v0.1.0`，代码锁定上游 `auto-ontology v1.4.0` 提交 `8bb47f29`）。

### 7.1 基于 NeMo Gym `0.7.0` 的双臂受控消融架构（Two-Arm Ablation）

评测流水线分为 `Ingest -> Semantic Compile -> NeMo Gym Benchmark` 三阶段，在完全锁定**同一底层大模型、同一温度系数、同一问题集与同一确定性 SQL 判分器**的前提下运行严格对照实验：

| 对照实验臂 | NeMo Gym 服务实现 | 输入给模型的上下文 | 工具与执行模式 |
| :--- | :--- | :--- | :--- |
| **Control 对照臂（`schema_only_sql`）** | `resources_servers/schema_only_sql/` | 自然语言问题 + 可选提示（`evidence`）+ **目标库全量原始 DDL 文本转储** | **零工具、零检索、零本体**，单轮直接生成 SQL（复刻 NeMo Gym 标准 `bird_sql` 基线） |
| **Treatment 实验臂（`auto_ontology_sql` / `auto_ontology_agent`）** | 进程内 `resources_servers/auto_ontology_sql/` 或容器化 `responses_api_agents/auto_ontology_agent/` | 仅自然语言问题（+ 可选 `evidence`，BEAVER Setting 0 下通过 `--no-evidence` 彻底剥离）；**零前置 DDL** | **多轮 `ReactSQLAgent`**，自主查询编译后的本体图谱、`pgvector` 与确定性护栏后提交 SQL |

评测判分器（`auto_ontology_eval/gym/exec_match.py`）**完全不使用主观的 LLM-as-a-Judge 评判 SQL**，而是直连目标数据库实测比对 Gold SQL 与预测 SQL 的结果集（支持 BIRD 官方集合等价 `EX`、MIT BEAVER 官方字符串去重 + 10 秒超时 `ex_acc`，以及 TIGER 单列置换等价规则），自动剔除基准集中本身执行报错或超时的损坏真值题（`drop_unusable_tasks`）。对比器 `compare.py` 内置 **5% 缺失输出健康门禁（`HEALTH_THRESHOLD = 0.05`）**——若因 API 限流导致超过 5% 题目无输出则拒绝生成标题结论以防限流噪音污染实验，并逐题输出本体**修好（`fixed`: Control $0 \to$ Treatment $1$）**与**改坏（`broke`: Control $1 \to$ Treatment $0$）**的翻转明细账本。

此外，仓库在 `auto_ontology_eval/extra_prompts.py` 中还提供了两项仅作用于实验臂的诊断性增强实验（默认关闭，文档要求单独披露）：零 LLM 的全库倒排字面量索引锚点 **`value_anchors`**，以及利用 `sqlglot` AST 骨架从 BIRD 9,428 道训练题中跨库检索结构范例的 **`structural_exemplars`**。

### 7.2 六大评测数据集全覆盖与公开榜单成绩

`auto-ontology-eval` 原生集成了跨越单库 OLTP、真实企业数仓、多轮歧义交互与长对话记忆的 **6 大基准测试集**：

| 基准数据集 | 存储引擎 | 评测规模与任务形态 | 核心特性与工程细节 |
| :--- | :--- | :--- | :--- |
| **1. Wide World Importers** | PostgreSQL | 41 题（微软 ERP 销售库移植） | 仓库自带 CSV 与自定义分析示例，免外部下载的开箱冒烟基准 |
| **2. BIRD** | SQLite | Dev 1,534 题 / Mini-Dev 500 题（11 库） | 支持 `"not useful"` 垃圾列本体剪枝与 `inputs/annotations/bird/` 人工认证叠加实验 |
| **3. BIRD-Interact** | PostgreSQL | Lite ~300 题 / Full 600 题（过滤 `category == "query"`） | 覆盖固定多轮澄清 **`c-Interact`** 与自由代理 **`a-Interact`**；完整实现 **Bird-Coin 经济预算账本**（`execute_sql=1.0`、`ask_user=2.0`），并内置补丁修复了上游官方 ADK Phase-1/2 快照重名误判 Bug |
| **4. BEAVER (BeaverBench)** | MySQL | 默认 `dw` 100 题采样（Seed 77）或全量 `dw/nova/neutron` | MIT 真实企业私有数仓基准（单库 Dump 达 ~2GB），`--no-evidence` 对应无人工提示的 Leaderboard Setting 0 |
| **5. FDABench-Lite** | SQLite | 169 道有效 SQL 子任务（15 库） | 提取自 KDD '26 FDABench-Lite 282 题中的单库金标 SQL 子任务 |
| **6. BEAM** | Postgres + `pgvector` | 每量级 20 篇长多轮会话（如 `100K` Token 级） | 验证非结构化对话本体图谱编译（按 `<corpus>_<revision>_<id>` 严格隔离 Owner 作用域），对标论文记忆基线 `0.358` |

在权威公开榜单与官方披露数据中，NVIDIA Auto-Ontology 取得了如下实绩：

| 公开榜单 / 基准 | 赛道设置 | 排名 | 核验准确率 / 指标 | 模型配置与对比参照 |
| :--- | :--- | :---: | :---: | :--- |
| **BEAVER Leaderboard** (`beaverbench.github.io`) | **Setting 0**（端到端无人工子任务与领域提示，`--no-evidence`） | **#1** | **14.1%** (`ex_acc`) | Auto-Ontology + `claude-opus-5-5`（超越 #2 ReFoRCE 的 `14.0%`，直观印证无语义治理下真实企业数仓的极端难度） |
| **BIRD-Interact Leaderboard** (`bird-interact.github.io`) | **`a-Interact`**（开放式多轮工具交互与用户澄清赛道） | **#1** | **41.95%** | Auto-Ontology + `claude-opus-5-5`（同时在 `README.md` 徽章获评 BIRD-Interact 榜首） |
| **BEAM 对话记忆基准** (`docs/conversation-retrieval-plan.md`) | 单轮语义检索 / 多轮 Agentic 对话检索 | — | **`0.856`**（单轮）/ **`0.868`**（Agentic 24K 窗口） | 源码设计文档记录的单轮路径显著优于同类图记忆方案 cognee（`0.794`），并配套对标原论文 `100K` 综合指标基线 `0.358` |

> [!NOTE]
> **数据透明度与未决边界说明（Unresolved & Caveats）**
> 1. **前沿闭源模型 vs 开源默认权重差异**：`auto-ontology-eval/README.md` 与 `model_routing.py` 显示，维护者冲击 BEAVER `#1`（14.1%）与 BIRD-Interact `#1`（41.95%）使用的是前沿模型路由配置（`azure/anthropic/claude-opus-5-5` 搭配 `nemotron-3.5-embed-1b-nvfp4`，且对照臂与实验臂使用同一模型保证消融公平）；而开源用户默认 `nvapi-` 配置使用的 `nvidia/nemotron-3.5-lightning-30b-a3b` 在上述两大外部榜单上的单独拆分得分尚未在公开榜单页单列披露。
> 2. **BIRD-Interact 子赛道拆分**：官方仓库声明了 BIRD-Interact 整体 `#1` 徽章及 `a-Interact` 41.95% 成绩，但 `c-Interact` 模式在 Lite 与 Full 仅查询子集（`category == "query"`）上的细项百分比未在外部公开检索摘要中单独列出。

---

## 八、业界语义层与企业本体方案深度横向对比

将 NVIDIA Auto-Ontology 置于当前数据与 AI 基础设施版图中，可以清晰看到它与传统确定性 BI 语义层、开源 Text-to-SQL 引擎及企业运营数字孪生平台在架构分工上的本质差异：

| 对比维度 | NVIDIA Auto-Ontology (`v1.4.0`) | dbt Semantic Layer (MetricFlow) / Cube | WrenAI (MDL) | Vanna.ai | Palantir Foundry Ontology |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **核心范式** | **自动编译型 Agent 业务本体图谱**（关系表 + 对话记忆 + ReAct 确定性护栏） | **确定性 BI 指标与多维查询编译器** | **基于 MDL 语义配置与 DataFusion 改写的问数引擎** | **扁平向量 RAG Text-to-SQL 库** | **企业全栈运营数字孪生平台**（Semantic + Kinetic + Dynamic） |
| **冷启动自动化程度** | **极高**：自动采样列值、识别无用列、推断并实测验证隐式外键、从历史 SQL 与对话挖掘图谱 | **低（纯人工代码优先）**：需数据工程师手写大量 YAML/JS 定义维度、度量与 Join DAG | **中低**：需人工通过 UI 或 JSON 显式建模 MDL 关系与计算字段 | **中**：批量向量化原始 DDL 与历史问答对，但**无结构化关系图谱** | **低（重度交付）**：依赖复杂数据管道与人工建模 Object/Link/Action |
| **SQL 生成与确定性** | **描述性图谱引导 + LLM 动态组句 + 四大代码级确定性护栏校验**；支持任意长尾探索查询 | **100% 确定性编译器**：同一指标请求编译为唯一确定 SQL，零语法/逻辑幻觉，但不支持模型外自由探索 | **混合式**：LLM 面向虚拟 MDL 视图写 Wren SQL，经 Apache DataFusion 转译目标方言 | **非确定性 Prompt 拼接**：Top-$k$ 扁平片段塞入 Prompt + 基础报错重试 | **确定性对象集 API + 事务级 Action 函数 + AIP Agent** |
| **缓存、物化与行级权限** | 无内置预聚合缓存；提供应用级 RBAC（Admin/Viewer）与 PII 标签，无动态行级过滤改写 | **企业 BI 级**：Cube 内置预聚合缓存与细粒度行/列级安全上下文（RLS）；dbt 强于 Git 版本化治理 | 视图级访问控制（商业版增强） | 极弱（仅向量检索层，依赖底层库自身权限） | **军工/大型企业级**：对象/单元格级 ACL、全链路审计与状态机管控 |
| **写回与业务执行（Kinetic）** | **纯只读分析层**（严禁任何写操作，连评测集也过滤为纯查询） | 纯只读分析与指标服务层 | 纯只读分析层 | 纯只读分析层 | **核心壁垒**：内置 Action/Function 事务写回 ERP/CRM 并驱动业务审批流 |
| **开放性与协议互通** | Apache-2.0；**原生支持 Apache Ossie 双向互通** + 无状态 OAuth MCP Server | 核心开源 + 商业云；dbt / Cube / Snowflake 均原生支持 **Apache Ossie** | AGPLv3 / OSS；私有 MDL JSON 规范 + MCP 支持 | MIT 客户端 + 商业云 | **高度封闭专有生态**，强平台锁定 |

### 核心架构张力与融合趋势

1. **“描述数据（Auto-Ontology）”与“编译计算（dbt / Cube）”并非零和替代，而是通过 Apache Ossie 走向互补**：
   - 传统语义层（Cube、MetricFlow、Snowflake Semantic Views）解决的是**核心看板与高管 KPI 的 100% 一致性**，但面对企业里数以百计缺乏文档的遗留表和开放式追问（如“为什么上月宾州寿司U盘退货率突然上升？”），人工 YAML 根本覆盖不过来。
   - Auto-Ontology 恰好补齐了**冷启动自动起草（Cold-Start Drafting）与长尾多跳探索（Ad-hoc Exploration）**。借助 **Apache Ossie** 标准，企业既可以将 dbt / Cube 中已沉淀的权威核心指标导入 Auto-Ontology 作为 `[certified]` 锚点，也可以用 Auto-Ontology 自动扫描遗留库并经专家认证后导出为 Ossie YAML，反向初始化 Snowflake Semantic Views 或 Cube 模型。
2. **相比扁平向量 RAG（Vanna.ai）的代际跨越**：扁平向量检索在面对多跳关联（`InvoiceLine -> Invoice -> Customer -> City -> StateProvince`）时极易漏掉中间无业务关键词的桥接表，也无法识别 `Customers` 与 `Customers_Archive` 的冲突。Auto-Ontology 证明了**“关系路径寻路（`find_join_path`）+ 统计基数校验（`fanout.py`）”必须建立在编译后的结构化图谱之上**。
3. **相比 Palantir Ontology 的清晰边界**：Palantir 的护城河在于将语义层（Object/Link）与业务动作写回层（Kinetic Actions）深度绑定到企业运营流中；Auto-Ontology 则保持了极致的轻量化与纯粹性——只做**跨异构数仓的只读分析与知识本体底座**，基于单机 Postgres + `pgvector` 即可在数分钟内拉起。

---

## 九、局限性评估、适用边界与对 DataPilot 的架构启示

### 9.1 Auto-Ontology 的客观局限性与工程演进空间

1. **多轮 ReAct 的延迟与 Token 成本**：由于采用零前置 Schema 的多步探测循环（上限 24 次工具调用、10 次 SQL 执行），复杂问题通常需要数次串行模型推理，端到端耗时往往在**十余秒至数十秒级**（MCP 客户端默认聊天超时设为 `900s`），不适合毫秒级高并发嵌入式报表刷新。
2. **最终 SQL 仍由大模型合成，非 100% 确定性编译器**：尽管配备了完备的代码护栏与 `[certified]` SQL 属性参考，面对同一问题的不同表述，LLM 仍可能在边缘过滤条件上写出不等价 SQL；财务法定报表级强确定性场景仍需配合确定性语义层或固化视图。
3. **缺乏引擎内建的细粒度行级/列级访问控制（RLS/CLS）**：当前 RBAC 仅区分全局 `admin` 与 `viewer` 两档角色，PII 标签仅用于隐藏采样值与元数据提示，并不会在 `run_sql` 执行时按登录用户动态改写 SQL 注入行级租户过滤条件或实时脱敏返回列，多租户数据隔离仍需依赖底层数仓凭据隔离。
4. **查询历史指标排序尚处早期**：`docs/architecture.md` 坦诚指出，历史 SQL 属性推荐（`sql_attribute_suggester.py`）的完整使用频次加权仍在演进中，冷启动阶段仍高度依赖领域专家的审查与认证（Certification）闭环。

### 9.2 适用与不适用场景判定

- **强烈推荐使用**：跨越多套遗留库/异构数仓（Snowflake/Databricks/Postgres 等）且缺乏显式外键与完备文档；业务术语存在多口径冲突需统一治理与血缘可解释；提问开放多变、物理 Schema 超出单次上下文预算；希望通过标准 MCP 将可信查数能力一次性赋能给 Cursor、Claude Desktop 及内部多个自研 Agent。
- **无需引入（避免过度设计）**：仅针对单一建模极其规范的宽表或星型模型、问题集固定且高频重复的场景——直接固化参数化 SQL 接口或轻量级 MetricFlow/Cube 视图成本更低、响应更快。

### 9.3 面向 DataPilot（Apache Doris + Google 产品数据）的降维吸收与四方架构拼图

站在 `DataPilot` 已调研的 **Cappy 26.4.0**（极简文件循环 + 内存 DuckDB）、**Agentic BI**（刚性 9 步 DAG + 五层 AST 硬护栏）与 **QwenPaw-Data 2.0**（双时间尺度进化 + 四图重型本体）三套方案之上，NVIDIA Auto-Ontology 恰好补上了**“遗留数仓自动化冷启动”**与**“自由 ReAct 循环内的 0-Token 确定性代码护栏”**两块最关键的工程拼图（且 Apache Doris 兼容 MySQL 协议，`sqlglot` 原生支持 `doris` / `mysql` 方言，代码级迁移成本极低）：

| NVIDIA Auto-Ontology 核心机制 | DataPilot 降维吸收形态（Python 3.12 + Apache Doris + DuckDB + Git） | 直接解决 Doris + Google 产品报表场景的什么痛点？ |
| :--- | :--- | :--- |
| **Pass 1/2 熔断采样与反统计巧合语义外键（`visit_enter.py` / `semantic_fk.py`）** | **离线 CLI 冷启动起草器（`datapilot ontology draft`）**：<br/>对 Doris 表跑带 3 次超时熔断的 1,000 行采样，提取 `distinct_ratio`、全样本日期格式、双胞胎归档表与经“区间填充率 + 实测 Join 探针”验证的候选关联，输出待审 Apache Ossie / Git YAML PR | 不用手工给上百张 Google 投放/归因/结算 Doris 表逐列写 YAML；自动过滤状态码 `1..10` 与自增 ID 碰巧重合的假外键，识别备份表与生产表 |
| **零前置 Schema + `Not-in-View` 视野强约束（`catalog.py` / `run_sql.py`）** | **按需语义检索 + 会话级 `shown_tables` 白名单闸门**：<br/>Agent 初始零 DDL 启动，调 `retrieve` 同时拿 `[certified]` 指标、表结构、Join 路径与 `SIMILAR` 近似表行数对比；未经 `retrieve` 展示的 Doris 表一律拒绝执行 SQL | 彻底根治宽表过多塞爆上下文，以及模型凭幻觉直接盲查未授权或未读过分区约束的 Doris 明细大表 |
| **四大 0-Token `sqlglot[c]` 确定性护栏（`fanout.py` / `empty_result.py` / `replayable.py` / `answer_numbers.py`）** | **嵌入 ReAct 工具层的毫秒级硬护栏套件**：<br/>1) `sqlglot(read="doris")` 只读 AST + 分区裁剪检查 + `difflib` 列名纠错<br/>2) 基于 `distinct_ratio < 1.0` 的 **Join Fan-out 扇出翻倍打回**<br/>3) 空结果三级单条件探针 + **`SELECT NULL` 快照反作弊**<br/>4) 执行后窄口径数字溯源核查 | 在不牺牲 ReAct 多跳探索灵活性的前提下，0-Token 毫秒级封死“投放消耗连明细表 `SUM` 翻倍”“渠道名大小写错配查出 0 行瞎编结论”两大生产事故 |
| **无外键解耦的 Schema 漂移快照（`*_attribute_review`）+ Apache Ossie 互通** | **Git YAML 口径绑定指纹（Schema-Drift Fingerprint）**：<br/>每条 `certified` 指标同步持久化依赖的 Doris 库表列名、字段类型与规范化 `sqlglot` SQL SHA-256；底层 Doris 表变更时 CI/启动自检直接标红 `incompatible` | Google 报表底层表字段改名或粒度切换时，第一时间精准熔断报警，绝不让失效旧 SQL 静默算出废口径 |
| **NeMo Gym 双臂受控消融 + 5% 健康门禁（`auto-ontology-eval`）** | **`pytest -m eval` 双臂消融账本（`compare.py` 模式）**：<br/>固定同一基座模型跑 `schema_only` vs `datapilot_ontology`，纯结果集确定性判分，内置 5% API 失败健康门禁，每次 PR 自动输出 `fixed / broke` 逐题翻转清单与 Token/轮次对比 | 让每一次本体 YAML 修订或护栏升级都有硬核的净增益（Lift）账本，杜绝“修好 A 报表悄悄改坏 B 报表” |

---

## 十、核心源码模块索引与参考资料

### 10.1 `NVIDIA/auto-ontology` 关键源码速查表

| 架构模块 | 仓库内相对路径 | 核心阅读看点 |
| :--- | :--- | :--- |
| **架构全景文档** | `docs/architecture.md`、`docs/mcp.md`、`docs/connections.md` | 编译与问数全步骤清单、是否调模型、默认开关与网络信任边界 |
| **单一事实源 Schema** | `auto_ontology/dal/schema.py` | 物理目录、语义本体、无外键漂移审查快照、时序对话图谱与 `pg_trgm` 索引 |
| **高维向量存储优化** | `auto_ontology/vdb/postgres.py` | 五集合隔离、2048 维 `halfvec` HNSW 索引改造与 `COPY` 零死锁批量 Upsert |
| **两阶段本体编译** | `auto_ontology/semantic/{compile,visit_enter,term_families,extension_tables,semantic_fk,bridge_tables,sql_attribute_suggester}.py` | 1000 行熔断采样、双层影子表隔离、统计巧合守卫、实测 Join 探针、`RERANK` 桥接归属与 `sqlglot[c]` 历史指标挖掘 |
| **ReAct 循环与四大护栏** | `auto_ontology/retrieval/text_to_sql/react/{loop,catalog,siblings,run_sql,fanout,empty_result,replayable,answer_synthesis,answer_numbers}.py` | 零前置 Schema ReAct 循环、五路混合检索、双胞胎表行数告警、只读 AST/视野门禁、扇出证明、空结果三级探针与数字溯源校验 |
| **可回答性与预测扩展** | `auto_ontology/retrieval/entity_coverage/`、`retrieval/kumo/`、`conversations/` | `[0,1]` 实体与采样常量覆盖度评分、DuckDB+PQL 预测管线、多源对话记忆图谱 |
| **Apache Ossie 互通** | `auto_ontology/server/model_interchange/`、`dal/model_interchange.py` | `0x414F494D` 咨询锁、`id OR imported_id` 双轨身份解析与五类预检冲突回滚 |
| **OAuth 网关与 MCP** | `frontend/auth/`、`mcp/auto_ontology_mcp/`、`skills/` | Better Auth OAuth 2.0 动态注册、不透明令牌实时验权、防头走私只读 MCP 与 3 套 NVSkills |

### 10.2 外部参考链接

- **Auto-Ontology 主仓库**：https://github.com/NVIDIA/auto-ontology
- **Auto-Ontology-Eval 评测套件**：https://github.com/NVIDIA/auto-ontology-eval
- **Apache Ossie 开放语义互换标准与 NVIDIA 转换器**：https://ossie.apache.org/ / https://github.com/apache/ossie-converters/tree/main/nvidia
- **BEAVER 企业数仓评测榜单**：https://beaverbench.github.io/#leaderboard
- **BIRD-Interact 交互式问数榜单**：https://bird-interact.github.io/
- **NVIDIA NeMo Gym 强化学习与评测框架**：https://github.com/NVIDIA-NeMo/Gym
