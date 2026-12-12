# DataPilot 架构设计文档

> **定位**：融合 Cappy 轻量产品骨架与 Agentic BI 确定性安全内核的智能问数 Data Agent。  
> **技术栈**：Python 3.11+ · FastAPI · LangGraph · `sqlglot` · DuckDB · Pydantic · dbt MetricFlow（可选插件）

---

## 1. 设计哲学与核心原则

DataPilot 的设计主线可以压缩为一句话：**知识交给文件，判断交给模型，边界交给代码**。

1. **双源取长补短，拒绝过度工程**
   - 吸收 **Cappy** 的产品敏捷性与交互体验：Git 文件知识库、受控工具循环、本地 DuckDB 结果表、工具双份输出、断线续订 SSE 流、功能开关渐进放量。
   - 吸收 **Agentic BI** 的生产可靠性内核：确定性放行路径（多层次 SQL 护栏）、精准局部回退、失败处置三档（Fail-closed 拒答底线）、历史成功 SQL 复用与评测闭环。
   - 初期明确**不做**重型企业设施（四引擎 RAG、自研 Steiner 树、四通道企业监控、15 种数据库全量适配），通过清晰接口预留平滑升级位。
2. **在线判官必须确定性**
   - 凡是每条查询必经的安全、权限、语法、成本校验，一律由确定性代码完成；大模型只负责意图理解、文档探索与内容生成。
3. **诚实优先于完整**
   - 宁可返回「无法安全回答」或「部分结果 + 超时提示」，也不在缺乏依据或校验失败时编造数字。
4. **统一 Python 技术栈**
   - 避免双运行时维护成本，后端 API、LangGraph 编排、SQL 解析守卫、DuckDB 二次计算及可选 MetricFlow 编译全部收敛在 Python 生态内。

---

## 2. 整体分层架构

```mermaid
flowchart TB
    subgraph L5["接入与协议层"]
        API["FastAPI REST API"]
        SSE["断线续订 SSE 流"]
    end

    subgraph L4["Agent 编排层（LangGraph 受控 ToolLoop）"]
        PRE["回合预处理与上下文装载"]
        LLM["模型推理与工具选择"]
        STOP["停止条件 & 三档失败路由"]
    end

    subgraph L3["知识与语义层"]
        GIT["Git 上下文仓库\nplaybooks/ · metrics/ · tables/"]
        RET["ContextRetriever 抽象\n默认文件检索 / 扩展 RAG"]
        MF["dbt MetricFlow 插件（可选）\nprioritized / exclusive"]
    end

    subgraph L2["SQL 护栏与执行层"]
        GUARD["五层确定性 SQL 护栏\nsqlglot · 权限 · 术语 · 成本"]
        EXEC["数仓执行器（隔离连接与凭据）"]
        DUCK["会话级本地 DuckDB\n查询结果表 & 二次 SQL"]
        DUAL["工具双份输出渲染\n模型精简文本 / 前端全量 JSON"]
    end

    subgraph L1["状态与可观测层"]
        DB[("应用元数据库\nSQLite / PostgreSQL")]
        CACHE[("SQL 模板缓存\n仅存 SQL 不存结果")]
        OBS["结构化日志 · Tracing · 评测集"]
    end

    API --> PRE
    SSE <--> L4
    PRE --> LLM
    LLM --> RET
    RET --> GIT
    LLM --> MF
    MF --> GUARD
    LLM --> GUARD
    GUARD --> EXEC
    EXEC --> DUCK
    DUCK --> DUAL
    DUAL --> STOP
    STOP -->|继续探索 / 护栏打回重试| LLM
    L4 --> DB
    L4 --> CACHE
    L4 --> OBS
```

---

## 3. 核心模块设计

### 3.1 Agent 编排：LangGraph 受控 ToolLoop

放弃死板的固定步数流水线，也放弃无约束的自由循环，采用 **LangGraph 显式状态图承载受控 ToolLoop**。

```mermaid
flowchart LR
    S["preprocess\n预处理与状态恢复"] --> A["agent_reason\n模型推理"]
    A -->|需要澄清| C["clarification\n向用户反问"]
    A -->|读文档/查本地库| T["general_tools\n文件/DuckDB/图表工具"]
    A -->|查数仓/调语义层| G["sql_guardrail\n五层确定性护栏"]
    G -->|通过| E["execute_warehouse\n执行并写入本地 DuckDB"]
    G -->|打回 & 重试 < 3| A
    G -->|连续 3 次打回| R["fail_closed\n拒答：无法安全回答"]
    T --> K["stop_check\n5 类防卡死检查"]
    E --> K
    K -->|未触发停止| A
    K -->|触发停止 / 完成| F["finalize\n状态归一并落盘"]
    C --> F
    R --> F
```

**关键约束机制：**

- **精准局部回退**：SQL 护栏打回时，错误原因直接作为工具反馈回到 `agent_reason` 重写 SQL，复用已检索的上下文，不重跑前置流程；单次查询 SQL 护栏打回上限 **3 次**。
- **五类纯函数防卡死停止条件**（位于循环之外，无外部状态依赖，便于单测）：
  1. 单回合最大步数上限（默认 `30`，复杂分析可配置至 `100`）；
  2. 连续无效工具调用上限（默认 `3`）；
  3. 单回合累计工具报错上限（默认 `10`）；
  4. 相同工具相同参数重复调用上限（默认 `3`）；
  5. 连续完全相同步骤上限（默认 `3`）。
- **失败处置三档**（判据：修正所需信息是否在系统内）：

| 故障类型 | 处置策略 | 原因 |
| --- | --- | --- |
| 请求未受理（限流、并发上限、临时网络抖动） | 指数退避重试 | 暂时性资源限制，无次优路径 |
| 已受理但未跑完（数仓执行超时） | 降级：返回部分结果 + 超时提示 | 反复重试同一重查询仍会超时，需改写查询 |
| 不可自愈且不可让步（缺资产、口径冲突、护栏 3 次打回） | **Fail-closed 拒答**「无法安全回答」 | 继续重试拿不到新证据，强答即错答 |

---

### 3.2 知识与语义层：三档渐进演进

业务知识以人机可读的文本文件托管在项目 Git 仓库中，实现版本控制、PR 审阅与回滚。

#### 默认档：Git 文件知识库（Phase 1）

- **目录约定与严格查阅顺序**：系统提示词强制模型按 `playbooks/`（业务分析手册）→ `metrics/`（指标口径定义）→ `tables/`（表结构与字段说明）的顺序查阅，禁止倒置。
- **导航机制**：每个目录维护 `index.md`（若缺失则按 Markdown frontmatter 自动生成索引）并注入系统提示词，模型按需通过 `list`、`read`、`search`、`grep` 查阅具体文件，避免全量塞入上下文。

#### 严谨档：可插拔 dbt MetricFlow 编译器（Phase 3 可选）

当项目需要把核心经营指标 100% 锁死且目标库在 MetricFlow 支持的 9 种方言内（`postgres`、`duckdb`、`motherduck`、`bigquery`、`snowflake`、`redshift`、`databricks`、`athena`、`trino`）时，可启用语义层插件：

- **纯编译定位**：MetricFlow 仅作为 SQL 编译器（注入禁止执行的只读客户端，通过 `explain()` 生成 SQL），不触碰数仓凭据；编译出的 SQL 必须回流至统一的 SQL 护栏与执行管道。
- **文档与产物分离**：同步命令将 `semantic_manifest.json` 存入模型不可见的 `.meta/` 目录，同时生成 `semantics/metrics/*.md` 与 `semantics/dimensions.md`（含可用维度与查询 JSON 示例）供模型发现。
- **三种运行模式**：
  - `disabled`：关闭语义工具，仅使用 `execute_sql`；
  - `prioritized`（默认）：优先走 `execute_semantic_query`，即席探索可降级手写受护栏保护的 SQL；
  - `exclusive`：将面向数仓的 `execute_sql` 替换为仅允许查本地 DuckDB 的受限版本，彻底禁止模型向数仓发手写 SQL。

#### 规模档：`ContextRetriever` 抽象接口（表规模 > 50–100 时扩展）

- 编排层只依赖统一的 `ContextRetriever` 接口，不耦合具体检索实现。
- Phase 1/2 采用「目录索引 + 全文搜索 + 历史成功 SQL 匹配」；未来表规模膨胀或业务用词与物理表名差异较大时，可无缝替换为「精确词表（R）+ 向量（V）+ 历史案例（D）并行、图关系（G）串行」的混合检索。

---

### 3.3 SQL 安全护栏体系

所有发往数仓的 SQL（包括手写 SQL、MetricFlow 编译 SQL、以及**缓存命中的历史 SQL**）必须依次通过五道确定性闸门：

| 顺序 | 护栏层 | 校验内容与拦截目标 | 阶段 |
| --- | --- | --- | --- |
| 1 | **语法解析层** | 使用 `sqlglot` 按目标库方言解析，拦截语法错误与畸形输入 | Phase 1 |
| 2 | **策略只读层** | 强制仅允许单条 `exp.Query` 查询语句，拦死 `INSERT`/`UPDATE`/`DELETE`/`DROP`/`CREATE` 及多语句注入 | Phase 1 |
| 3 | **Schema 与权限层** | 解析所有基础表引用并与活 Schema 核对（识别不存在或歧义表）；校验用户/角色表级权限（`table_access`）与已同步表白名单（`allow_listed_only`） | Phase 1 |
| 4 | **术语与口径绑定层** | 校验关键业务指标/术语是否按官方口径引用与过滤（防止如 GMV 与净销售额混用、遗漏默认过滤条件） | Phase 2 |
| 5 | **成本与扫描量层** | 通过 `EXPLAIN` 或数仓 dry-run 预估扫描量/行数，超过阈值（如默认 500GB 或自定义上限）直接拦截并提示缩小范围 | Phase 2 |

> **缓存铁律**：SQL 缓存只存「问题特征 → SQL 模板」映射，**不缓存查询结果**（避免脏数据），且命中缓存**只免去模型生成，不免去五层护栏校验**。

---

### 3.4 执行隔离、本地 DuckDB 与工具双份输出

1. **执行与凭据隔离**
   - 数仓连接凭据仅在执行器内部解析加载，不暴露给 Agent 提示词或工具返回文本；执行结果统一将 `NaN` / `Infinity` / `NA` 归一为 `null`，日期转为 ISO 8601。
2. **会话级本地 DuckDB 结果表**
   - 每次数仓查询成功后，全量结果自动写入当前会话对应的本地 DuckDB 表（以 `query_id` 命名）。
   - 多轮追问（如「把低于 50 万的城市剔除重排」）或跨查询二次计算（如把销售查询与退货查询结果联立算退货率）直接对本地 DuckDB 执行 SQL，毫秒级响应、零远程数仓压力。
3. **工具双份输出契约**
   - 每个数据类工具返回统一结构：`{ llm_text, ui_payload, query_id }`。
   - **`llm_text`（给模型）**：严格截断为最多 **40 行**、单格最多 **255 字符**，并附带总行数、列名和 `query_id`，防止大结果集撑爆上下文。
   - **`ui_payload`（给前端）**：保留完整结构化数据（或分页句柄），供前端表格分页、图表渲染与导出。

---

### 3.5 流式交互与状态落盘（断线续订）

- **回合与连接解耦**：每次用户提问生成一个持久化 `turn_id`，Agent 循环在独立后台任务中运行，流式事件写入事件缓冲/存储并向订阅的 SSE 连接推送。
- **断线不中断**：浏览器刷新、切后台或断网导致 HTTP 连接关闭时，后台回合继续跑完并落盘；客户端重连携带 `turn_id` 即可续订剩余事件。
- **结束状态归一**：无论回合是正常结束、触发停止条件还是被用户手动中止，落盘前统一将未完成的工具片段标记为明确终态（`interrupted` / `output-error`），确保数据库里的消息随时可直接渲染。

---

## 4. 端到端数据流示例

以一次包含「跨查询二次计算 + 多轮追问」的典型对话为例：

```mermaid
sequenceDiagram
    participant U as 用户前端
    participant API as FastAPI & SSE
    participant AG as LangGraph Agent
    participant GD as SQL 护栏
    participant WH as 远程数仓
    participant DK as 本地 DuckDB

    U->>API: 提问：查各城市销售额与退货额，算退货率 Top 10
    API->>AG: 创建 turn_id 并启动后台循环
    AG->>AG: 查阅 playbooks/ → metrics/ → tables/
    AG->>GD: 提交 SQL-1（销售额）与 SQL-2（退货额）
    GD->>GD: 依次过语法/只读/权限/术语/成本五道闸
    GD->>WH: 校验通过，执行查询
    WH-->>DK: 全量结果写入 query_1、query_2 表
    DK-->>AG: 返回双份输出（模型看前 40 行，前端拿全量）
    AG->>DK: 在本地 DuckDB 联立 query_1 与 query_2 算退货率 Top 10
    DK-->>AG: 毫秒级返回二次计算结果
    AG-->>API: 推送分析结论与图表配置（断线仍继续落盘）
    API-->>U: SSE 实时渲染结果与可分页全量表
```

---

## 5. 分阶段演进路线与功能开关

遵循「默认关闭、逐步开启」原则，所有高阶能力通过配置开关独立控制，分三阶段交付：

### Phase 1：最小可用闭环（MVP）
- **目标**：跑通单库问数 + 多轮本地二次分析的完整端到端链路。
- **范围**：
  - FastAPI 基础对话接口 + LangGraph 受控 ToolLoop（含 5 类防卡死停止条件）；
  - Git 上下文目录读取工具（`list` / `read` / `grep` / `search` + `index.md` 注入）；
  - SQL 护栏前 3 层（`sqlglot` 语法 + 只读单语句 + 活 Schema/白名单校验）；
  - 单数据源适配器（优先支持 DuckDB / PostgreSQL / MySQL 之一）+ 会话级本地 DuckDB 结果表 + 工具双份输出。
- **验收**：能完成多轮追问与跨查询二次计算；任何 DDL/DML/越权表 SQL 拦截率 100%。

### Phase 2：生产级可靠性加固
- **目标**：补齐 Agentic BI 的确定性防线与量化评测能力。
- **范围**：
  - SQL 护栏第 4、5 层（核心术语/口径绑定校验 + `EXPLAIN` 成本扫描上限）；
  - 失败处置三档（指数退避重试 / 超时部分降级 / 护栏 3 次打回 Fail-closed 拒答）；
  - SQL 模板缓存（只存 SQL 不存结果，命中仍过护栏）；
  - 内置 20–30 题黄金评测集与自动化回归脚本（统计简单/复杂查询准确率、护栏拦截率、P50/P95 延迟）。
- **验收**：黄金集简单查询准确率 ≥ 95%，无护栏绕过与编造数字案例。

### Phase 3：产品化与规模扩展（按需开启）
- **目标**：面向多用户协作与中大型数仓场景。
- **范围**：
  - 断线续订 SSE 流与前端图表/报表呈现；
  - 可选 dbt MetricFlow 语义编译插件（`prioritized` / `exclusive` 模式）；
  - 表规模超 50–100 张时，为 `ContextRetriever` 接入向量（V）与表关系图（G）混合检索；
  - MCP 客户端/服务端支持（接入非结构化文档知识库或对外暴露问数能力）。

---

## 6. 已知边界与设计取舍

| 取舍项 | 获得的收益 | 需要接受的代价与升级阈值 |
| --- | --- | --- |
| 初期用 Git 文件替代向量/图 RAG | 零向量库运维，人机共用一份文档，极易调试 | 表数量超过 50–100 张或业务黑话与列名差异大时召回下降 → 触发 Phase 3 接入混合 RAG |
| MetricFlow 作为可选插件而非强制底座 | 不受 9 种方言限制，支持 MySQL/ClickHouse/Doris 与自由即席分析 | 未启用 MetricFlow 时，复杂多表 Join 仍依赖表文档质量与护栏自愈 |
| 工具输出截断给模型（40 行 / 255 字符） | 稳定控制上下文长度与 Token 成本 | 若模型需要全量统计特征，必须引导其通过本地 DuckDB 写聚合 SQL 而非肉眼看明细 |
| 统一 Python 单栈 | 部署简单、LangGraph/`sqlglot`/DuckDB/MetricFlow 原生协同 | 高并发实时协同编辑等前端重交互能力需单独引入前端框架配合 |
