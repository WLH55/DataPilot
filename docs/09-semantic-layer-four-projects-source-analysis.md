# 四大 Data Agent 项目语义层实现原理调研（源码核验版）

> **文档定位**：专门聚焦 **语义层（Semantic Layer / Context / Ontology）** 的真实实现原理，面向重新设计 DataPilot 语义层提供可核验的工程参考。  
> **核验基准与证据来源**：
> - **Cappy 26.4.0**：本地逆向解包源码 `D:\AI\自媒体\学习\reverse-engineering\cappy-26.4.0-source`（已直接核验 TS/Python 源文件）
> - **QwenPaw-Data 2.0**：GitHub 开源仓库 [`agentscope-ai/QwenPaw-Data`](https://github.com/agentscope-ai/QwenPaw-Data)（`main` 分支，已直接核验 `semantic_config` 与 `context_manager` 源码及 README）
> - **NVIDIA Auto-Ontology**：GitHub 开源仓库 [`NVIDIA/auto-ontology`](https://github.com/NVIDIA/auto-ontology)（`main` 分支，已直接核验 `dal/`、`semantic/`、`retrieval/text_to_sql/react/`、`server/zones/` 源码；部分编译与护栏细节交叉引用 [04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)）
> - **Agentic BI（NewtonData）**：无公开源代码，依据架构调研笔记 [02-agentic-bi-deep-research.md](./02-agentic-bi-deep-research.md) 整理
>
> **关联文档**：[01-cappy](./01-cappy-deep-research.md) · [02-agentic-bi](./02-agentic-bi-deep-research.md) · [03-qwenpaw-data-2.0](./03-qwenpaw-data-2.0-deep-research.md) · [04-nvidia-auto-ontology](./04-nvidia-auto-ontology-deep-research.md) · [05-对比问答](./05-data-agent-comparison-and-qa.md) · [06-整体架构](./06-datapilot-architecture-design.md) · [07-ADR](./07-datapilot-architecture-decisions.md)

---

## 一、四大项目语义层全景横向对比

先给一句话结论：**四家项目没有任何一家靠“把一堆物理表直接扔给 AI”解决串表与乱 Join 问题**。真正决定效果上限的，是它们各自对“资产结构、模块边界、关联路径、SQL 生成权”的工程切分。

```mermaid
flowchart LR
    subgraph C["Cappy 26.4.0 (文件优先 + 可选编译器)"]
        C1["Markdown 目录 (playbooks/metrics/tables)"] --> C2["index.md 索引 + explore 子 Agent"]
        C2 --> C3["AI 写 SQL 或 MetricFlow 无网编译"]
    end

    subgraph Q["QwenPaw-Data 2.0 (关系配置 + 图谱域隔离)"]
        Q1["12 实体关系表 (domain/dataset/caliber/physical_join)"] --> Q2["编织进图库 (Zone + domain_id 硬过滤)"]
        Q2 --> Q3["MCP 查图 + AI 写 SQL"]
    end

    subgraph N["NVIDIA Auto-Ontology (自动本体 + 0-Token 护栏)"]
        N1["PG 17 + pgvector (两阶段编译 + 漂移快照)"] --> N2["retrieve 混合召回 + find_join_path"]
        N2 --> N3["AI 写 SQL + 四大确定性护栏"]
    end

    subgraph A["Agentic BI (YAML 契约 + 确定性管道)"]
        A1["三层 9 类 YAML (含带权 Join 与规则)"] --> A2["R/V/G/D 检索 + Steiner 树规划"]
        A2 --> A3["AI 受控填 SQL + 五层 AST 硬护栏"]
    end
```

| 对比维度 | **Cappy 26.4.0**（已验本地源码） | **QwenPaw-Data 2.0**（已验 GitHub 源码） | **NVIDIA Auto-Ontology**（已验 GitHub 源码） | **Agentic BI**（文档调研） |
| :--- | :--- | :--- | :--- | :--- |
| **存储载体** | Git Markdown 文件（可选挂 dbt `semantic_manifest.json`） | **关系配置表（SQLite / Hologres）→ 编织入图库（Neo4j / Holo AGE）** | 单库 **PostgreSQL 17 + `pgvector`**（支持 Apache Ossie YAML 包互通） | Git 9 类 YAML → 离线同步到 R/V/G/D 四引擎 |
| **核心维护资产** | `playbooks/` 剧本、`metrics/` 指标、`tables/` 单表文档、`RULES.md`（+可选 MetricFlow manifest） | 物理层（数据源/表/列/`physical_join`）、逻辑层（`domain`/`dataset`/`dimension_dict`/`metric_dict`/`metric_caliber`/`verified_query`）、知识与偏好层（`Entity`/`Event`/`UserMemory`） | 物理目录、`term` 术语、`column_attribute` 属性、`sql_attribute` 指标公式、`custom_analysis`、`column__semantic_fk`、`term_family`、`zone`/`tag`/`rule` | L1 表/列/带权 Join 契约、L2 术语与指标绑定、L3 `business_rule` 禁令与三级审批 `certified` Few-shot |
| **报表模块 / 业务域隔离** | **弱隔离**：靠 `playbooks/` 目录引导查阅顺序，无结构化业务域硬边界 | **强隔离（一等公民 `domain`）**：逻辑节点 key 带 `domain`，检索 API 支持在 Top-K 前按 `domain_id` 硬过滤 | **中弱（偏版本防重与权限）**：`zone` 做权限/分组；防串表主要靠 `term_family` 区分新旧前缀副本与 `siblings` 实时行数对比 | **静态隔离**：按业务域 YAML 切分 + 用户角色白名单 |
| **表间 Join 管理与防错** | MD 模式手写在 `# 关联关系`；MetricFlow 模式由 dbt entity 自动连表 | 显式维护 **`physical_join` 表**（用 ID 引用防改名漂移），编织成 `(Table)-[:JOINS]->(Table)` 边 | 自动推断（采样包含率 + 统计巧合守卫 + 真库 `JOIN` 探针），运行时 `find_join_path` 禁跨库、禁逆向造假边、补全复合键 | 人工维护 `join` YAML 与风险权重 `join_cost`，用 **KMB Steiner 树**选路，CTE 预聚合破鸿沟陷阱 |
| **在线检索机制** | 无向量库：`index.md`（或 frontmatter 自动摘要）注入 Prompt + `read/grep/search` + `explore` 子 Agent | `ctx_pipeline` 并行语义拆分与实体扩展 + 锚点多路召回 + 重排 + 策略卡 + 图路径选取；MCP 提供向量/全文/Cypher 工具 | `retrieve` 零 LLM 融合：向量语义召回 + 未覆盖物理对象回退 + `pg_trgm` / 引号精确匹配 + `find_join_path` + 近似表行数探测 | **R（词表）+ V（向量）+ D（认证 Few-shot）并行**，拿到锚点后 **G（图谱）串行**扩展 |
| **SQL 生成方式** | **双轨三档**：`prioritized`（优先编译，兜底 AI 写）、`exclusive`（纯 MetricFlow 编译）、`disabled`（纯 AI 写） | **纯 AI 写 SQL**（无确定性 SQL 编译器） | **纯 AI 写 SQL**（无确定性 SQL 编译器）+ 四大 0-Token 确定性护栏 | **确定性选路 + AI 受控填 SQL** + 五层 `sqlglot` AST 硬护栏 |
| **漂移检测与治理** | `cappy sync` 局部刷新自动区，保留人工 `# 描述` 与 `# 关联关系` | `explore_state` 存表结构 SHA-1 指纹；编辑层与图运行层经 `weave_task` 编织分离 | **无外键漂移快照表**（`column_attribute_review` / `sql_attribute_review`），删列改类型后保留认证并标红 `incompatible` | Git PR + CI 引用完整性校验 + 三级审批晋升 `certified` |
| **核心短板** | MetricFlow **不支持 Doris / MySQL**；无 AST 业务语义护栏（扇出/漏分区）；无模块硬隔离 | 依赖 Neo4j / Holo AGE 图库与编织/Undo 恢复栈，中小团队运维较重 | `zone` 不做报表模块口径隔离；默认无显式“业务域/报表模块”硬边界；偏重单库自动建模 | “一问一 SQL”刚性管道阻碍多步归因；人工维护 9 类 YAML 与边权冷启动成本高 |

---

## 二、Cappy 26.4.0 语义层实现原理（本地源码核验）

Cappy 的核心思路是**“把业务知识当代码文件管理，让 AI 像读代码库一样读数仓”**。默认不建向量数据库，需要强指标管控时再外挂 dbt MetricFlow 作为“无网 SQL 编译器”。

### 2.1 目录资产组织与读写分离合并

从 `apps/backend/src/components/ai/cappy-context-structure.tsx`、`cli/cappy_core/commands/init.py` 和 `apps/backend/src/utils/cappy-context-paths.ts` 可确认其知识库分为四类文件：

- **`playbooks/`**：领域分析剧本（一个业务分析主题一个 `.md` 文件），说明怎么做分析、用哪些指标和表。
- **`metrics/`**：指标与维度定义文档，含公式、维度、示例 SQL 和注意事项。
- **`tables/`**：按 `type={<database_type>}/database={<database_name>}/schema={<schema_name>}/table={<table_name>}.md` 层级存放的单表说明文档。
- **`RULES.md` / `prompts/`**：业务规则与各渠道（Web、Slack、Teams 等）的系统提示词覆盖文件。

其中，`apps/backend/src/utils/cappy-context-paths.ts` 将 `tables/`、`repos/` 以及 `templates/`、`tests/` 前缀标记为机器生成路径（`isGeneratedContextPath`），其余目录归为人工可维护区。

**最实用的工程细节——单表文档读写分离合并**：在 `cli/cappy_core/commands/sync/providers/databases/table_file.py` 中，Cappy 把每张表的 Markdown 拆成两类一级标题区块（同时能识别代码块围栏，避免 SQL 里的 `# 注释` 误切标题）：
- **人工手写区**（`HANDWRITTEN_SECTIONS = ("描述", "关联关系")`）：同步时**原样保留**，绝不覆盖。
- **机器同步区**（`SECTION_TITLES`）：`columns` → `# 表结构`、`preview` → `# 数据采样`、`profiling` → `# 数据剖析`、`query_history` → `# 查询历史`、`ai_summary` → `# AI 摘要`。重跑 `cappy sync` 时，`merge_table_file` 只替换这些自动区块的正文，同时保留 YAML frontmatter 与其他自定义标题。

> 通俗理解：相当于给每张表的说明书划出“人写备注格”和“系统自动刷新格”。数仓改了字段类型，自动重刷表结构，不会把工程师辛苦写的业务坑点冲掉。

### 2.2 零向量库导航与查阅顺序约束

- **目录索引生成**：`apps/backend/src/services/context-index.service.ts` 中的 `readContextIndex` 会优先读取目录下的 `index.md`；如果不存在，就自动扫描该目录 Markdown 文件的 frontmatter，提取 `name` 和 `description` 拼出带虚拟路径的索引清单（例如 `- [名称](/路径) — 一句话说明`）。对 `tables/` 目录使用 `OBJECT_FILE_PATTERN`（匹配 `key=value.md` 文件名）递归扫描。
- **强制查阅顺序**：`cappy-context-structure.tsx` 与 `apps/backend/src/components/ai/system-prompt.tsx` 把目录索引注入 System Prompt 尾部，并规定模型**必须按 `playbooks/` → `metrics/` → `tables/` 的顺序查阅**，且不要主动乱翻子目录（如 `metrics/dimensions/`、`playbooks/tools/`、`playbooks/docs/`），只有父文档引用时才按需读取。
- **复杂检索隔离**：遇到跨多表、模糊词问题时，主 Agent 通过 `task` 工具委派只读的 `explore` 子 Agent 翻文件，避免大量文档内容挤爆主对话窗口。

### 2.3 模块隔离与权限现状

`apps/backend/src/services/project-context-path-access.service.ts` 实现了路径级访问校验（`assertProjectContextPathAllowed` / `isProjectContextPathAllowed`）：拒绝非法路径字符、禁止模型访问 `config.yaml`，并把规范化后的虚拟路径交给 `warehouseTableAccess` 校验。

需要如实指出两点源码实情：
1. 在当前解包版本的 `apps/backend/src/services/user-group-context-access.service.ts` 中，`resolveProjectContextAccess` 仅校验项目成员角色，返回的 `warehouseTableAccess` 为 `{ enforced: false }`（即默认未强开启表级路径隔离）。
2. Cappy 没有一等公民的“报表模块 / 业务域”硬边界，避免查实时看板时串到月报表的能力主要靠 `playbooks/` 里的自然语言指引。

### 2.4 dbt MetricFlow 无网编译器与三档模式

当项目开启强指标管控时，Cappy 走了一条很克制的集成路径：

1. **产物同步**：`cli/cappy_core/commands/sync/providers/semantic_layer/provider.py`（`sync_semantic_layer`）将 `semantic_manifest.json` 复制到隐藏路径 `.meta/semantic_layer/semantic_manifest.json`（对 Agent 文件工具隐藏，防止模型直接啃巨大 JSON），同时自动生成给模型读的文档：`semantics/metrics/<metric>.md`、`semantics/dimensions.md` 和 `semantics/README.md`。
2. **只编译不连库**：`cli/cappy_core/semantic_layer/metricflow.py` 实现了一个 `_CompileOnlySqlClient`，把 `query()`、`execute()`、`dry_run()` 三个执行方法**全部直接抛出 `NotImplementedError("Cappy executes the compiled SQL itself")`**。也就是说，MetricFlow 永远拿不到数据库账号密码，只负责把结构化的 `SemanticQuery(metrics, group_by, where, order_by, limit, start_time, end_time)` 编译成 SQL 字符串，再统一交回 `execute_sql` 管道去走权限和执行。
3. **工具参数契约**：`apps/shared/src/tools/execute-semantic-query.ts` 要求 `group_by` 用 `entity__dimension` 命名（如 `customer__region`、`metric_time__month`），`where` 必须包裹模板语法（如 `{{ Dimension('customer__region') }} = 'EMEA'`、`{{ TimeDimension('metric_time', 'day') }} >= '2024-01-01'`），返回结果额外包含 `compiled_sql` 与 `database_id`。
4. **三档运行模式**（`apps/backend/src/services/semantic-layer.service.ts` + `system-prompt.tsx`）：
   - `prioritized`：同时开放 `execute_semantic_query` 和 `execute_sql`，提示词要求优先用语义指标查询，未覆盖的长尾问题再回退手写 SQL；
   - `exclusive`：直接关闭远程数仓 `execute_sql`（`isWarehouseSqlEnabled("exclusive") === false`），只允许用 `execute_semantic_query` 取数，再用 `duckdb_local` 做本地结果二次加工；
   - `disabled`：不启用语义查询工具。
5. **致命方言限制**：`metricflow.py` 中的 `METRICFLOW_DIALECTS` 仅包含 9 个映射（`athena`、`bigquery`、`databricks`、`duckdb`、`motherduck`、`postgres`、`redshift`、`snowflake`、`trino`），**原生不支持 Apache Doris 和 MySQL**（虽然表文档层 `DATABASE_TYPE_LABELS` 支持渲染 `doris` 和 `mysql` 的 Markdown 文档）。

---

## 三、QwenPaw-Data 2.0 语义层实现原理（GitHub 源码核验）

查验真实仓库 `agentscope-ai/QwenPaw-Data` 后可以看到，它的语义层实现比技术报告里更具体、也更贴合企业多报表模块场景——核心特征是 **“编辑态关系表（`semantic_config`）→ 编织同步 → 运行态三区图谱（`context_manager`）”** 的双层分离架构。

### 3.1 编辑态 12 实体关系建模契约（`semantic_config/tables.py`）

在 `packages/qwenpaw-data-context/src/semantic_config/tables.py` 中，QwenPaw-Data 使用 SQLAlchemy Core 明确划分了物理层、逻辑语义层和工程探查层（除早期兼容表 `biz_domain` / `dataset_meta` / `dimension` / `metric_lib` 外，正式读写收敛到新版 12 实体契约；多值字段统一用 `$$$` 分隔）：

**物理层（管“有哪些真实库表，以及它们能不能连”）：**
- `datasource`：数据源编码、名称、类型与连接配置。
- `physical_table`：真实物理全名（`table_name`）、DDL 原始注释（`table_comment`）、分区键（`partition_keys`）。
- `table_column`：通过 `table_id` 外键逻辑关联物理表（故意不冗余存 `table_name`，防物理表改名时全表刷数据），存数据类型、是否主键、是否可空、注释和高频取值采样 `sample_values`。
- **`physical_join`**：显式登记允许的物理连表关系——`left_table_id`、`left_column_ids`（支持复合多列 `$$$` 拼接）、`right_table_id`、`right_column_ids`、`join_type`（`inner` / `left_outer` 等）。

**逻辑语义层（管“业务域/报表模块边界、维度和指标口径”）：**
- **`domain`（业务域）**：不再直接绑定单一数据源；它涉及哪些数据源（`datasource_scope`）完全由该域下已挂载的数据集自动派生。`packages/qwenpaw-data-context/src/semantic_config/services/domain_scope.py` 会在数据集增删改同一事务内调用 `recompute_domain_scope` 重算，并用补齐两侧 `$$$` 分隔符的方式做精确匹配（防止 `mysql-3f2a` 误命中 `mysql-3f2a1b9c`）。
- **`dataset`（逻辑数据集）**：同时归属 `domain_id` 和 `datasource_id`。其 `source` 字段支持两种形态——`weave_assembler.py` 的 `_is_sql_source` 通过是否以 `SELECT` / `WITH` 开头自动判断它是 SQL 视图还是物理表名（表式数据集还会自动从 `table_column.sample_values` 补齐样例值）。
- `dataset_column_meta`（别名 `dataset_field`）：数据集字段描述与主外键标记。
- `dimension_dict` + `dataset_dimension`：把**域内共享维度字典**（名称、同义词、维度类型、层级 `child_dimensions`、优先级）与**在具体数据集上的取值表达式**（`expr` + `value_example`）拆开。
- **`metric_dict` + `metric_formula_lib`（别名 `metric_caliber`）**：把“指标名”和“具体口径实现”拆成一对多——同一个“广告消耗”指标，可以在不同数据集/不同时间窗口（`time_window`）下挂不同口径，并标注三态可加性（`additive` / `semi_additive` / `non_additive`，见 `weave_assembler.py:_cm_additivity`）与是否默认口径（`is_default`）。
- `verified_query`：挂在 `domain_id` 下的人工验证黄金问答（`question` → `verified_sql`）。

**工程探查层（不进 12-sheet 工作簿交换契约）：**
- `explore_scope`：每个数据源的自动探查白名单/黑名单（`schemas`、`include_patterns`、`exclude_patterns` 支持保留标记 `@date_suffix` 过滤日期分片表）、采样上限与表数上限。
- `explore_state`：按表记录探查状态与 `fingerprint`（SHA-1 结构指纹，仅覆盖列名/类型/主键/可空，不包含注释和采样值）。
- `weave_task`：记录语义编织同步任务状态、心跳与取消标记。

### 3.2 运行态图谱 Schema 与三区作用域（`context_manager/schema/graph.py`）

`packages/qwenpaw-data-context/src/semantic_config/services/weave_assembler.py` 把关系表里的资产装配成统一 payload，导入图数据库（Neo4j 或 Hologres AGE）。其单一事实源 `packages/qwenpaw-data-context/src/context_manager/schema/graph.py`（说明见 `schema/README.md`）定义了 4 个 `Zone`：

| Zone 区域 | 核心节点类型 | 职责 |
| :--- | :--- | :--- |
| **`metadata`（元数据与语义区）** | `DataSource`、`Domain`、`Dataset`、`DatasetField`、`Dimension`、`Metric`、`MetricCaliber`、`VerifiedQuery`、`Table`、`Column` | 对应关系表编织过来的业务域、口径、物理表和字段 |
| **`knowledge`（业务知识区）** | `Entity`（业务实体）、`Event`（业务事件） | 沉淀制度文档里的实体与变更事件，挂 `PARTICIPATION` / `HIERARCHY` / `COMPOSITION` / `INFLUENCE` / `ASSOCIATION` 边 |
| **`user`（用户偏好区）** | `User`、`UserMemory` | 存储个人/工作区记忆，通过 `REFERS_TO` 指向指标、维度、列、实体或事件 |
| **`_internal`（内部区）** | `MGSyncState`、`RecoveryStackHead`、`UndoBatch` | 仅供编织同步和事务回滚恢复使用，对外 Schema 概览隐藏 |

关键边关系设计非常干净：
- 统一包含边 `HAS`：`Domain → Dataset/Dimension/Metric`、`DataSource → Table`、`Table → Column`、`Dataset → DatasetField`、`Metric → MetricCaliber`、`User → UserMemory`。
- 物理关联边：`JOINS`（`Table → Table`）。
- 语义映射边：`AVAILABLE_IN`（`Dataset → DataSource`）、`MAPS_TO_FIELD`（`Dimension → DatasetField`）、`DIMENSION_BINDING`（`Dimension → Dataset`）、`CALIBER_ON`（`MetricCaliber → Dataset`）、`ANCHORED_TO`（`VerifiedQuery → Domain`）。
- 知识路由桥接边：`SURFACE_DOMAIN`、`SURFACE_METRIC`、`SURFACE_DIMENSION`（把业务实体/黑话直接桥接到对应业务域、指标或维度）。

**怎么实现“不串报表模块”的硬隔离？**
1. **Key 级隔离**：逻辑节点的确定性主键都包含 `owner_id` 与 `domain`（如 `Metric` 的 key 由 `("owner_id", "domain", "name")` 生成，`VerifiedQuery` 由 `("owner_id", "domain", "question_hash")` 生成），全局轨与个人轨以及不同业务域之间的同名对象天然分开。
2. **检索前硬过滤**：从 `packages/qwenpaw-data-context/src/context_manager/mcp/README.md` 可以直接核验，MCP 暴露的 `search_graph_vector` 和 `search_graph_fulltext` 两个工具都接受可选参数 `domain_id` 和 `datasource_id`，**明确在排序和 Top-K 截断之前取交集过滤**（而不是查完再过滤）：
   - 仅支持 `domain_id`：`Domain`、`Metric`、`Dimension`、`VerifiedQuery`；
   - 仅支持 `datasource_id`：`DataSource`、`Table`、`Column`（表和列仅支持全文检索）；
   - 两者都支持：`Dataset`、`DatasetField`、`MetricCaliber`；
   - 若传入不兼容的 `node_types` 与过滤参数，直接报错拒绝，绝不静默忽略或退回全图搜索。

### 3.3 在线检索编排与 SQL 生成方式

在 `packages/qwenpaw-data-context/src/context_manager/api/ctx_pipeline.py` 的 `_run_pipeline_front` 中，在线检索走了一条多阶段图召回管线：
1. 并发执行**语义拆分**（`semantic_split_for_retrieval`，拆出检索 facet）与**实体/别名扩展**（`build_anchor_recall_queries`）；
2. 调用 `resolve_anchors_multi` 做全文 + 向量多路锚点召回；
3. 并发执行锚点重排（`rerank_anchor_set`）与策略卡召回（`StrategyCardRetriever`）；
4. 执行路径决策（`decide_with_path`）、收集候选边与路径选取（`gather_candidate_edges` / `resolve_paths_steps`），合出最小子图返回给 Host。

MCP 服务还直接向 Agent 开放 `get_graph_schema`、`query_graph`（原生只读 Cypher / Holo AGE SQL）、`execute_read` 等工具。**QwenPaw-Data 没有内置确定性 SQL 编译器**，最终查询 SQL 仍由大模型基于召回的域内口径、Join 边和黄金 SQL 编写。

**优缺点总结**：`domain` + `dataset` + `metric_caliber` + `physical_join` 的建模粒度极度贴合“一个数仓支撑多个报表模块、同一指标有多套口径表”的企业现状；但代价是需要维护 Neo4j / Hologres AGE 图库、双写编织任务和恢复栈，对中小研发团队偏重。

---

## 四、NVIDIA Auto-Ontology 语义层实现原理（GitHub 源码核验）

NVIDIA Auto-Ontology 的强项不是人工按报表模块建模，而是 **“单库 PG 17 全包 + 两阶段自动化冷启动建本体 + 极严密的 Join 防伪与 0-Token 执行护栏”**。

### 4.1 存储模型与“无外键漂移快照”（`auto_ontology/dal/schema.py`）

后端采用**纯 SQLAlchemy Core（弃用 ORM）**，主键统一为不透明文本 UUID，表名约定严格（实体表无 `__`，关联边表恰好一个 `__`，如 `table__term`、`column__has_attribute`、`column__semantic_fk`）。核心表按职责分为四组：

- **物理目录层**：`catalog_database`、`catalog_schema`、`catalog_table`、`catalog_column`、`column__foreign_key`、`column__foreign_key_constraint`（保留复合外键分组名，防多列外键只连了一列）、`table__join`（模型导入的显式表连接）。
- **语义本体层**：
  - `term`（业务概念，带 `synonyms` 数组、`name_certified`/`description_certified` 认证标记、`generation_status` 区分模型生成与兜底占位）+ `table__term`；
  - `column_attribute`（挂在概念下的列属性）+ `column__has_attribute`（注意：外键列本身不建属性，而是走语义外键边指向目标表主键属性）；
  - `sql_attribute`（可复用的指标 SQL 表达式）+ `sql_attribute__term` + `sql_attribute__sql`；
  - `custom_analysis`（已保存的定制分析 SQL）；
  - `term_family` + `term__term_family`（派生出的前缀表家族，如 `OLD_*` vs `NEW_*`）；
  - **`column__semantic_fk`**（语义外键边，记录推断方法、值包含率、实测连接验证标记）。
- **治理与标签层**：
  - `zone` + `zone_target` + `zone__member`（`auto_ontology/dal/zones.py` 与 `auto_ontology/server/zones/router.py`）：`zone_target` 是多态表，用 `CheckConstraint("num_nonnulls(database_id, schema_id, table_id) = 1")` 指向库/Schema/表任一层级，主要服务于管理分组与成员权限，而不是报表模块口径隔离；
  - `tag` + `tag_target` + `rule` + `rule__tag`（`auto_ontology/dal/rules.py`）：保存搜索规则自动打标签（支持删规则时通过 `keep_tags` 保留或级联撤回，并联动重算列与 SQL 属性的 PII 标签）。
- **解耦式 Schema 漂移快照表**：`column_attribute_review` / `column_attribute_review_binding` 与 `sql_attribute_review` 刻意**不对 `catalog_*` 建外键约束**。一旦数仓重新采集时物理列被删或改类型，人工认证快照不会被 `CASCADE` 级联抹掉，而是保留下来标红 `incompatible` 提醒 Drift。

向量检索方面（详见 [04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)），采用 PG `vdb` Schema 物理隔离 5 张表并转为 `halfvec` 建 HNSW 索引，避免高频对话数据淹没低频核心表与指标。

### 4.2 两阶段自动本体编译（`auto_ontology/semantic/compile.py`）

`run_semantic_compilation` 受全局并发上限（`SEMANTIC_LLM_MAX_INFLIGHT = 6`）保护，按两阶段执行：

- **Pass 1（单表并发探查，按序提交，`pipeline.py` / `visit_enter.py`）**（算法细节见 [04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)）：
  - 对尚未绑定 `Term` 的表做 1,000 行采样（连续 3 次超时自动熔断）；
  - 计算 `distinct_ratio` 唯一率、批量复核全表空列、用 `datetime.strptime` 验证 100% 样本才写入日期格式；
  - 抽取单表核心 `Term`、同义词与列描述。
- **Pass 2（跨表全局对齐，`compile.py` 已直接核验阶段顺序）**：
  1. `resolve_term_families`：把成套前缀副本（如 `OLD_ROOMS`、`NEW_ROOMS`）归为兄弟家族，禁止跨代乱连；
  2. `resolve_extension_tables`：对归档/扩展表（如 `Cities_Archive`）剥夺自身主键属性，降级指向权威主表；
  3. `resolve_semantic_fks`：结合向量、值包含率、**稠密小整数统计巧合守卫**（防状态码 `1~10` 撞上自增主键 `1~10000`）与**真库 `JOIN` 探针**（返回 0 行直接丢弃），并消歧多外键默认路径；
  4. `attach_unmatched_fk_columns`：把未匹配上的外键列兜底挂回本表术语；
  5. 挖掘历史 SQL 生成 `SqlAttribute`、用 `build_bridge_tables_sql_attributes`（结合 8B Rerank）处理多对多桥接表指标、调用 `describe_column_attributes` 批量补齐精准属性描述。

### 4.3 零前置 Schema 的 `retrieve` 与严格 Join 寻路

在 `auto_ontology/retrieval/text_to_sql/react/context.py` 与 `catalog.py` 中，ReAct Agent 启动时不塞任何表结构，每次按需调用**完全不调用 LLM** 的 `retrieve(query, kinds, purpose)`：

1. **语义向量召回**（`_meaning_hits`）：按类型配额检索 `term`（8）、`column_attribute`（15）、`sql_attribute`（3）、`custom_analysis`（3）。
2. **未覆盖物理对象回退**（`_uncovered_physical_hits`）：专门捞出没有被语义对象覆盖的外键列和纯桥接表（搜索 `table: 10, column: 20`，过滤已覆盖项后保留 `table: 3, column: 5`）。
3. **标识符精确检索**（`_identifier_words` / `_quoted_names`）：识别下划线、连字符、数字、驼峰词及反引号/双引号包裹的词，用 `pg_trgm` 精准召回向量容易漏掉的编码词（如 `CDSCode`、`T-BIL`）。
4. **最短合法 Join 路径注入**（`auto_ontology/dal/attributes.py:find_join_path`）：
   - **禁止跨库 Join**：两端表 `database_id` 不同直接拒绝并返回空列表；
   - **禁止逆向造假边**：路径查询直接走 `_find_table_join_hops` 读取 `column__semantic_fk` 与 `column__has_attribute`（`schema.py` 注释里专门强调了为什么不走双向 `SEMANTIC_FK`——否则路径会从一张表的 `customer_id` 跳到公共目标再逆向跳进另一张无关表的 `customer_id`，凭空捏造错误 Join）；
   - **补全复合外键**：`_composite_key_pairs` 会查出复合外键里的其余列对放到 `also` 字段，防止模型漏写联合连接键；同时标注 `trim` 与列类型差异以便补齐 `TRIM`/`CAST`。
5. **近似双胞胎表行数对比**（`siblings.py`）：发现字段高度重合的相似表时现场跑 `SELECT COUNT(*)`，把行数和独有列差异直接亮给模型。

### 4.4 纯 AI 写 SQL + 四大 0-Token 确定性护栏

Auto-Ontology **没有 SQL 编译器**，而是依靠 `ToolContext`（`context.py`）和确定性代码校验管死模型输出（护栏细节见 [04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)）：
1. **视野门禁（`shown_tables`）**：`run_sql` 与 `submit` 强校验 SQL 引用的每张表必须在本轮 `retrieve` 中实际展示过（含 JOIN 路径、SIMILAR 提示提到的表），防模型凭记忆盲猜表名。
2. **基数证明扇出拦截（`fanout.py`）**：只拦截采样画像能 100% 证实存在 `1:N` 重复连接键的放大聚合，避免误伤。
3. **空结果三级谓词探针与反作弊（`empty_result.py` / `replayable.py`）**：返回 0 行时拆出单条件测试、大小写/空格归一化救援、真实枚举值回显；拦截模型偷懒提交 `SELECT NULL` 充当空结果。
4. **答案数字溯源（`answer_numbers.py`）**：对比正文数字与查询结果集及其派生集合，不一致则打回或确定性降级。

此外，项目集成 `apache-ossie-nvidia-auto-ontology`，支持导出/导入 Apache Ossie 标准的 `semantic_model.yaml`、`ontology.yaml`、`mapping.yaml` 三文件包，实现开放语义互通。

---

## 五、Agentic BI 语义层实现原理（架构调研汇总）

> 说明：Agentic BI 无公开源代码，以下内容基于项目内调研笔记 [02-agentic-bi-deep-research.md](./02-agentic-bi-deep-research.md) 整理。

Agentic BI 面向强监管合规场景（“宁可拒答不猜错数字”），采用**“语义治理平面（Git + YAML 离线审批）”与“在线数据平面（LangGraph 确定性状态机）”物理隔离**的设计：

1. **三层 9 类 YAML 资产**：
   - **L1 元数据契约**：`table`、`column`、带权 `join`（边权由历史 Join 行数、外键基数、**人工高危风险标注 `0.2` 兜底**、历史频次四项合成，防止行数少但会翻倍的桥接表被误选为“低成本”）；
   - **L2 术语绑定**：`term` 到 `metric` 的强映射与计算公式；
   - **L3 业务规则**：`business_rule` 同时在两个位置生效——生成前写入 Prompt 引导，生成后由 AST 护栏强制拦截；外加经**三级人工审批**打标的 `certified` Few-shot（严禁把仅仅“语法跑通”的 SQL 自动收录）。
2. **R / V / G / D 四引擎检索**：
   - 第一批**并行**：**R**（精确词表/倒排）、**V**（向量语义）、**D**（已认证 Few-shot，同时卡死已审核、余弦相似度 ≥ 0.95、置信度 ≥ 0.9、历史失败 ≤ 3 四道门槛）；
   - 第二批**串行**：**G**（图遍历），等 R/V 拿到命中资产 ID 后拉出关联表与 Join 边。
3. **KMB Steiner 树规划与鸿沟陷阱改写**：
   - 在生成 SQL 前，用 `networkx` 的 KMB 近似 Steiner 树算法从带权 Join 图中裁出连通目标表的最小代价子图；求得空树直接降级或拒答。
   - 针对双事实表鸿沟陷阱（`N ← 1 → N`），强制各自在 CTE 中先聚合到连接键粒度后再做 `1:1 LEFT JOIN`，消除笛卡尔放大。
4. **9 步固定管道 + 五层 `sqlglot` AST 硬护栏**：
   - 由确定性 `StateGraph` 编排，SQL 生成后串行过：① 语法闸 → ② 策略红线闸（只读/权限硬拒绝不重试）→ ③ AST 结构与列白名单（含 `business_rule`）→ ④ 术语口径必带过滤闸 → ⑤ `EXPLAIN` 物理成本闸。
   - 语义缓存命中（≥ 0.92）只跳过检索/规划/生成，**只存 SQL 不存结果，且命中后必须重新闯过五层护栏**；护栏打回仅局部跳回 SQL 生成节点（上限 3 次），仍不过则 `Fail-Closed` 诚实拒答。

---

## 六、对 DataPilot 重新设计语义层的核心启发

对照这四个项目的真实实现与 DataPilot 面对的核心痛点（多个报表模块各有专表、跨 Doris 与 MySQL、不能串模块、不能乱 Join、控制维护成本），可以提炼出四条清晰的参考坐标：

| DataPilot 关切问题 | 四家源码里最值得借鉴的做法 | 需明确规避的陷阱 |
| :--- | :--- | :--- |
| **1. 语义资产到底要维护哪些？** | 融合 **QwenPaw-Data 的分层精简模型** + **NVIDIA 的漂移快照** + **Cappy 的手写/自动分区**：① `Domain`（报表模块）② `Table / Dataset`（字段/主键/分区/采样/PII，自动刷新不冲掉人写备注）③ `JoinEdge`（显式关联与基数）④ `Metric` + 多口径 `Route/Caliber`（公式 + 三态可加性）⑤ `Rule & Event`（排坑规则/单位换算/发版调价）⑥ `VerifiedQuery`（人工认证黄金 SQL） | 避开 Agentic BI 冷启动手写 9 类重型 YAML 与人工打全量边权；避开把业务坑点（归因延迟、币种、单位）写死在 Python 内核里 |
| **2. 怎么防止查某个报表模块时串到别的模块的表？** | 直接吸收 **QwenPaw-Data 的一等公民 `domain_id` 强隔离**：逻辑数据集/维度/指标/黄金 SQL 均归属模块，检索和 `Not-in-View` 视野门禁在 Top-K 之前按模块硬过滤 | 不能像 Cappy 那样只靠 `playbooks/` 文案叮嘱 AI，也不能像 Auto-Ontology 的 `zone` 只做权限分组而不隔离业务口径 |
| **3. 怎么区分哪些表能 Join、哪些不能？** | **QwenPaw-Data 显式 `physical_join` 登记** + **NVIDIA `find_join_path` 方向与复合键校验**（禁跨库直连、禁逆向造假边）+ **`fanout` 扇出/鸿沟陷阱硬拦截**（跨模块或两张未预聚合事实表直接拦死） | 不能只靠大模型自己“猜字段名相同就 Join”，也不要因为没声明物理外键就放任盲连或跳过真实数据验证 |
| **4. AI 写 SQL 还是确定性编译器？** | 四家中仅 Cappy 接了 MetricFlow，但它**不支持 Apache Doris 和 MySQL**；其余三家均采用 **“结构化语义缩小范围 + AI 写 SQL + 代码确定性硬护栏”**。若高频标准报表需要极致确定性，可在同一套语义模型上额外评估是否叠加“单表/预定义指标轻型 SQL 编译器”形成双轨 | 不要强行绑定不支持 Doris 的 MetricFlow，也不要为了 100% 禁用 AI 写 SQL 而堵死长尾异动下钻和跨源分析能力 |
