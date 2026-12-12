# DataPilot 架构设计文档

> **定位**：兼具「模型自由探索上限」与「可管理、可审计确定性交付」的智能问数 Data Agent。  
> **技术栈**：Python 3.11+ · FastAPI · LangGraph · `sqlglot` · DuckDB · Pydantic · dbt MetricFlow（可选插件）

---

## 1. 设计哲学与核心原则

DataPilot 的设计主线可以压缩为一句话：**知识交给文件，判断交给模型，底线交给代码，约束随模型进化**。

1. **融合双源，拒绝僵化 Harness**
   - 吸收 **Cappy** 的产品敏捷性与交互体验：Git 文件知识库、轻量工具循环、本地 DuckDB 结果表、工具双份输出、断线续订 SSE 流、功能开关渐进放量。
   - 吸收 **Agentic BI** 的生产可靠性内核：确定性放行路径（多层 SQL 护栏）、精准局部回退、失败处置三档（Fail-closed 拒答底线）、历史成功 SQL 复用与评测闭环。
   - **顺应模型进化（Anti-fragile Harness）**：不在代码里把认知路径写死。基础设施安全与审计作为**永不松口的硬底线**，而面向当前模型短板的认知约束（强制步骤、术语校验、提示词模板等）全部做成可降级、可卸载的策略钩子，避免未来底层模型变强后被旧框子限死。
2. **同一底座，双模式策略驱动（`HarnessPolicy`）**
   - 不维护两套 Agent 代码，而是用声明式策略驱动同一套 LangGraph 引擎在 **`exploratory`（探索模式）** 与 **`governed`（严格治理模式）** 之间无缝切换。
3. **诚实与可审计优先**
   - 所有工具调用、查阅文档、生成 SQL、护栏命中与结果摘要全程落盘可追溯；在严格治理模式下，宁可拒答「无法安全回答」，也不在缺乏依据时编造数字。
4. **统一 Python 技术栈**
   - 后端 API、LangGraph 编排、SQL 解析守卫、DuckDB 二次计算及可选 MetricFlow 编译全部收敛在 Python 生态内，降低多运行时维护成本。

---

## 2. 双模式 Harness 设计（不变底线 + 可变策略）

### 2.1 永不松口的四条硬底线（两种模式共用）

无论底层模型多强、处于哪种运行模式，以下 4 条基础设施边界始终由确定性代码强制执行：

1. **只读与防注入**：`sqlglot` 永远拦截 DDL/DML（`INSERT`/`UPDATE`/`DELETE`/`DROP`/`CREATE`）及多语句注入。
2. **权限与凭据隔离**：用户/角色表级权限（`table_access`）与表白名单始终生效，数仓凭据仅在执行器内部使用，绝不进入模型上下文。
3. **全链路可审计**：每回合生成的 `audit_id` 串联起全部工具调用、查阅的文档路径、执行 SQL、护栏判定结果、耗时与行数摘要，完整落盘。
4. **防失控与上下文保护**：基础防卡死停止条件、会话级本地 DuckDB、工具双份输出（模型截断 / 前端全量）默认生效。

### 2.2 `exploratory` 与 `governed` 双模式对照

在硬底线之上，通过 `HarnessPolicy` 切换运行形态：

| 维度 | 探索模式（`exploratory` · 自由发挥） | 严格治理模式（`governed` · 严格监督） |
| --- | --- | --- |
| **设计目标** | 释放模型推理与探索上限，适合归因分析、长尾问题、临时即席查询 | 保证口径 100% 一致与结果可审计，适合核心经营指标、财务报表、对外/高管出数 |
| **编排自由度** | 开放式 ToolLoop：不锁死查阅顺序与推理路径，允许自主试探 Schema、跨表组合、本地 DuckDB 反复下钻 | 确定性受控流程：必须先命中已认证口径/资产再生成查询，按规定节点推进，护栏打回仅局部重试（上限 3 次） |
| **语义层策略** | `prioritized` 或自由文档模式：优先参考官方指标，允许手写 SQL 探索未建模字段 | `exclusive`（接 MetricFlow 时禁掉数仓手写 SQL）或强口径绑定，仅允许查已治理资产 |
| **非安全护栏行为** | **软护栏（Warn & Inform）**：术语偏离或成本偏高时提醒模型自查，并在回答中显式注明口径假设，不轻易硬拦截 | **硬拦截（Hard Block）**：五层护栏全部硬性阻断，未通过绝不执行 |
| **失败处置** | 允许模型降级探索替代路径、通过 `clarification` 与用户互动收敛 | 严格三档处置：限流退避重试 / 超时给部分结果 / 护栏 3 次打回直接 **Fail-closed 拒答** |
| **输出契约** | 流畅分析结论 + 图表 + 可展开查看 SQL | 强制附带**口径版本、引用资产路径、实际执行 SQL 与审计 ID** |

### 2.3 模式切换与防僵化机制

- **三级切换粒度**：支持项目级默认模式、前端对话界面一键切档（探索 / 严谨），以及针对高风险场景（如定时报表投递、命中核心财务指标、数据导出）自动升档至 `governed`。
- **护栏消融（Harness Ablation）**：审计日志持续记录每层可变护栏的拦截率与误杀率。每次升级更强的底层模型时，使用黄金评测集跑消融实验——若某层认知补丁已零触发或反而拉低复杂题准确率，可直接降级为警告或卸载，让 Harness 随模型进化持续减负。

---

## 3. 整体分层架构

```mermaid
flowchart TB
    subgraph L5["接入与协议层"]
        API["FastAPI REST API"]
        SSE["断线续订 SSE 流"]
    end

    subgraph L4["Agent 编排层（LangGraph 策略驱动引擎）"]
        POL["HarnessPolicy 策略解析\nexploratory / governed"]
        PRE["回合预处理与上下文装载"]
        LLM["模型推理与工具选择"]
        STOP["停止条件 & 模式化失败路由"]
    end

    subgraph L3["知识与语义层"]
        GIT["Git 上下文仓库\nplaybooks/ · metrics/ · tables/"]
        RET["ContextRetriever 抽象\n默认文件检索 / 扩展 RAG"]
        MF["dbt MetricFlow 插件（可选）\nprioritized / exclusive"]
    end

    subgraph L2["SQL 护栏与执行层"]
        HARD["不变安全底线（始终 Hard Block）\nsqlglot 只读 · RBAC 权限 · 凭据隔离"]
        SOFT["可变治理护栏（按 Policy: Warn / Block）\n术语口径绑定 · 扫描成本上限"]
        EXEC["数仓执行器"]
        DUCK["会话级本地 DuckDB\n查询结果表 & 二次 SQL"]
        DUAL["工具双份输出渲染\n模型精简文本 / 前端全量 JSON"]
    end

    subgraph L1["状态、审计与可观测层"]
        DB[("应用元数据库\nSQLite / PostgreSQL")]
        CACHE[("SQL 模板缓存\n仅存 SQL 不存结果")]
        AUDIT["全链路审计日志 · 护栏消融统计 · 评测集"]
    end

    API --> POL
    SSE <--> L4
    POL --> PRE
    PRE --> LLM
    LLM --> RET
    RET --> GIT
    LLM --> MF
    MF --> HARD
    LLM --> HARD
    HARD --> SOFT
    SOFT --> EXEC
    EXEC --> DUCK
    DUCK --> DUAL
    DUAL --> STOP
    STOP -->|继续探索 / 护栏打回重试| LLM
    L4 --> DB
    L4 --> CACHE
    L4 --> AUDIT
```

---

## 4. 核心模块设计

### 4.1 Agent 编排：LangGraph 策略驱动引擎

使用 LangGraph 显式状态图承载同一套主循环，具体约束强度由当前回合的 `HarnessPolicy` 决定：

```mermaid
flowchart LR
    S["preprocess\n加载 HarnessPolicy 与上下文"] --> A["agent_reason\n模型推理"]
    A -->|需要澄清| C["clarification\n向用户反问"]
    A -->|读文档/查本地库| T["general_tools\n文件/DuckDB/图表工具"]
    A -->|查数仓/调语义层| H["hard_safety_guard\n不变底线：语法/只读/权限"]
    H -->|不通过| A
    H -->|通过| G["policy_guard\n可变护栏：口径/成本"]
    G -->|通过 / 探索模式软警告| E["execute_warehouse\n执行并写入本地 DuckDB"]
    G -->|治理模式打回 & 重试 < 3| A
    G -->|治理模式连续 3 次打回| R["fail_closed\n拒答：无法安全回答"]
    T --> K["stop_check\n5 类防卡死检查"]
    E --> K
    K -->|未触发停止| A
    K -->|触发停止 / 完成| F["finalize\n状态归一并写入审计日志"]
    C --> F
    R --> F
```

**核心控制机制：**

- **精准局部回退**：护栏打回时，错误信息直接作为工具反馈回到 `agent_reason` 重写 SQL，复用已检索上下文，不重跑前置流程；`governed` 模式下单次查询护栏打回上限 **3 次**。
- **五类纯函数防卡死停止条件**（位于循环之外，无外部状态依赖，便于单测）：
  1. 单回合最大步数上限（`exploratory` 默认 `30` 可配至 `100`，`governed` 默认更紧凑）；
  2. 连续无效工具调用上限（默认 `3`）；
  3. 单回合累计工具报错上限（默认 `10`）；
  4. 相同工具相同参数重复调用上限（默认 `3`）；
  5. 连续完全相同步骤上限（默认 `3`）。
- **严格治理模式下的失败处置三档**（判据：修正所需信息是否在系统内）：

| 故障类型 | 处置策略 | 原因 |
| --- | --- | --- |
| 请求未受理（限流、并发上限、临时网络抖动） | 指数退避重试 | 暂时性资源限制，无次优路径 |
| 已受理但未跑完（数仓执行超时） | 降级：返回部分结果 + 超时提示 | 反复重试同一重查询仍会超时，需改写查询 |
| 不可自愈且不可让步（缺资产、口径冲突、护栏 3 次打回） | **Fail-closed 拒答**「无法安全回答」 | 继续重试拿不到新证据，强答即错答 |

---

### 4.2 知识与语义层：三档渐进演进

业务知识以人机可读的文本文件托管在项目 Git 仓库中，实现版本控制、PR 审阅与回滚。

#### 默认档：Git 文件知识库（Phase 1）

- **目录约定**：按 `playbooks/`（业务分析手册）、`metrics/`（指标口径定义）、`tables/`（表结构与字段说明）组织。`governed` 模式强制要求模型按 `playbooks/` → `metrics/` → `tables/` 顺序查阅；`exploratory` 模式仅作推荐引导，不锁死路径。
- **导航机制**：每个目录维护 `index.md`（若缺失则按 Markdown frontmatter 自动生成索引）并注入系统提示词，模型按需通过 `list`、`read`、`search`、`grep` 查阅具体文件，避免全量塞入上下文。

#### 严谨档：可插拔 dbt MetricFlow 编译器（Phase 3 可选）

当项目需要把核心经营指标 100% 锁死且目标库在 MetricFlow 支持的 9 种方言内（`postgres`、`duckdb`、`motherduck`、`bigquery`、`snowflake`、`redshift`、`databricks`、`athena`、`trino`）时，可启用语义层插件：

- **纯编译定位**：MetricFlow 仅作为 SQL 编译器（注入禁止执行的只读客户端，通过 `explain()` 生成 SQL），不触碰数仓凭据；编译出的 SQL 必须回流至统一的安全护栏与执行管道。
- **文档与产物分离**：同步命令将 `semantic_manifest.json` 存入模型不可见的 `.meta/` 目录，同时生成 `semantics/metrics/*.md` 与 `semantics/dimensions.md`（含可用维度与查询 JSON 示例）供模型发现。
- **与双模式联动**：`exploratory` 模式默认映射 `prioritized`（优先用指标工具，允许手写 SQL 探索）；`governed` 模式默认映射 `exclusive`（将数仓 `execute_sql` 替换为仅允许查本地 DuckDB 的受限版本，强制数仓查询只走指标编译）。

#### 规模档：`ContextRetriever` 抽象接口（表规模 > 50–100 时扩展）

- 编排层只依赖统一的 `ContextRetriever` 接口，不耦合具体检索实现。
- Phase 1/2 采用「目录索引 + 全文搜索 + 历史成功 SQL 匹配」；未来表规模膨胀或业务用词与物理表名差异较大时，可无缝替换为「精确词表（R）+ 向量（V）+ 历史案例（D）并行、图关系（G）串行」的混合检索。

---

### 4.3 SQL 安全护栏体系（硬底线 + 策略护栏）

所有发往数仓的 SQL（包括手写 SQL、MetricFlow 编译 SQL、以及**缓存命中的历史 SQL**）必须依次经过五层护栏：

| 顺序 | 护栏层 | 级别 | `exploratory` 行为 | `governed` 行为 | 阶段 |
| --- | --- | --- | --- | --- | --- |
| 1 | **语法解析层**（`sqlglot`） | 硬底线 | 拦截并反馈模型修正 | 拦截并计入 3 次重试 | Phase 1 |
| 2 | **策略只读层**（仅单条 `exp.Query`） | 硬底线 | **硬拦截** DDL/DML/多语句 | **硬拦截** DDL/DML/多语句 | Phase 1 |
| 3 | **Schema 与权限层**（活 Schema / RBAC / 白名单） | 硬底线 | **硬拦截**越权表与不存在表 | **硬拦截**越权表与未同步表 | Phase 1 |
| 4 | **术语与口径绑定层**（防 GMV ≠ 销售额等偏离） | 可变策略 | **软警告**（提示模型自查并注明口径） | **硬拦截**（必须严格匹配官方口径） | Phase 2 |
| 5 | **成本与扫描量层**（`EXPLAIN` / dry-run 阈值） | 可变策略 | 软警告（超高危阈值仍硬熔断） | **硬拦截**（超阈值拒绝执行） | Phase 2 |

> **缓存铁律**：SQL 缓存只存「问题特征 → SQL 模板」映射，**不缓存查询结果**（避免脏数据），且命中缓存**只免去模型生成，不免去安全护栏校验**。

---

### 4.4 执行隔离、本地 DuckDB 与工具双份输出

1. **执行与凭据隔离**
   - 数仓连接凭据仅在执行器内部解析加载，不暴露给 Agent 提示词或工具返回文本；执行结果统一将 `NaN` / `Infinity` / `NA` 归一为 `null`，日期转为 ISO 8601。
2. **会话级本地 DuckDB 结果表**
   - 每次数仓查询成功后，全量结果自动写入当前会话对应的本地 DuckDB 表（以 `query_id` 命名）。
   - 多轮追问（如「把低于 50 万的城市剔除重排」）或跨查询二次计算（如把销售查询与退货查询结果联立算退货率）直接对本地 DuckDB 执行 SQL，毫秒级响应、零远程数仓压力。
3. **工具双份输出契约**
   - 每个数据类工具返回统一结构：`{ llm_text, ui_payload, query_id, audit_meta }`。
   - **`llm_text`（给模型）**：严格截断为最多 **40 行**、单格最多 **255 字符**，附带总行数、列名和 `query_id`，防止大结果集撑爆上下文。
   - **`ui_payload`（给前端）**：保留完整结构化数据（或分页句柄），供前端表格分页、图表渲染与导出。

---

### 4.5 流式交互与状态落盘（断线续订）

- **回合与连接解耦**：每次用户提问生成一个持久化 `turn_id` 与 `audit_id`，Agent 循环在独立后台任务中运行，流式事件写入事件缓冲/存储并向订阅的 SSE 连接推送。
- **断线不中断**：浏览器刷新、切后台或断网导致 HTTP 连接关闭时，后台回合继续跑完并落盘；客户端重连携带 `turn_id` 即可续订剩余事件。
- **结束状态归一**：无论回合是正常结束、触发停止条件还是被用户手动中止，落盘前统一将未完成的工具片段标记为明确终态（`interrupted` / `output-error`），确保数据库里的消息随时可直接渲染。

---

## 5. 端到端数据流示例

以一次包含「策略选择 + 跨查询二次计算 + 多轮追问」的典型对话为例：

```mermaid
sequenceDiagram
    participant U as 用户前端
    participant API as FastAPI & SSE
    participant AG as LangGraph Agent
    participant GD as 硬底线 + 策略护栏
    participant WH as 远程数仓
    participant DK as 本地 DuckDB

    U->>API: 提问（附带模式：exploratory 或 governed）
    API->>AG: 解析 HarnessPolicy，创建 turn_id 与 audit_id
    AG->>AG: 查阅 Git 知识库（治理模式强校验口径，探索模式自由翻阅）
    AG->>GD: 提交 SQL-1（销售额）与 SQL-2（退货额）
    GD->>GD: 硬底线必过；口径/成本按 Policy 执行 Warn 或 Block
    GD->>WH: 校验通过，执行查询
    WH-->>DK: 全量结果写入 query_1、query_2 表
    DK-->>AG: 返回双份输出（模型看前 40 行，前端拿全量）
    AG->>DK: 在本地 DuckDB 联立 query_1 与 query_2 算退货率 Top 10
    DK-->>AG: 毫秒级返回二次计算结果
    AG-->>API: 写入全链路审计日志并推送结论（断线仍继续落盘）
    API-->>U: SSE 实时渲染结果、图表与审计来源
```

---

## 6. 分阶段演进路线与功能开关

遵循「默认关闭、逐步开启」原则，所有高阶能力与可变护栏通过 `HarnessPolicy` 开关独立控制，分三阶段交付：

### Phase 1：最小可用闭环（MVP）
- **目标**：跑通单库问数 + 双模式配置骨架 + 多轮本地二次分析的完整端到端链路。
- **范围**：
  - FastAPI 基础对话接口 + `HarnessPolicy` 配置模型（定义 `exploratory` / `governed`）；
  - LangGraph 策略驱动主循环（含 5 类防卡死停止条件）；
  - Git 上下文目录读取工具（`list` / `read` / `grep` / `search` + `index.md` 注入）；
  - 三条硬底线护栏（`sqlglot` 语法 + 只读单语句 + 活 Schema/白名单校验）+ 基础全链路审计日志；
  - 单数据源适配器 + 会话级本地 DuckDB 结果表 + 工具双份输出。
- **验收**：能完成多轮追问与跨查询二次计算；任何 DDL/DML/越权表 SQL 在两种模式下拦截率均为 100%。

### Phase 2：双模式深化与可消融评测闭环
- **目标**：拉满 `governed` 模式的确定性防线，并建立随模型进化的消融评测体系。
- **范围**：
  - 可变策略护栏（术语口径绑定 + `EXPLAIN` 成本扫描上限，支持 `warn` / `block` / `off` 三态）；
  - `governed` 模式下的失败处置三档（指数退避重试 / 超时部分降级 / 护栏 3 次打回 Fail-closed 拒答）；
  - SQL 模板缓存（只存 SQL 不存结果，命中仍过护栏）；
  - 内置 20–30 题黄金评测集与**护栏消融脚本**（统计简单/复杂题准确率、每层护栏拦截率与误杀率、P50/P95 延迟）。
- **验收**：`governed` 模式无护栏绕过与编造数字案例；`exploratory` 模式在开放探索题上显著高于刚性流水线。

### Phase 3：产品化与规模扩展（按需开启）
- **目标**：面向多用户协作与中大型数仓场景。
- **范围**：
  - 断线续订 SSE 流、前端模式切换开关与图表/报表呈现；
  - 可选 dbt MetricFlow 语义编译插件（`exploratory` → `prioritized`，`governed` → `exclusive`）；
  - 表规模超 50–100 张时，为 `ContextRetriever` 接入向量（V）与表关系图（G）混合检索；
  - MCP 客户端/服务端支持（接入非结构化文档知识库或对外暴露问数能力）。

---

## 7. 已知边界与设计取舍

| 取舍项 | 获得的收益 | 需要接受的代价与升级阈值 |
| --- | --- | --- |
| 同一底座 + `HarnessPolicy` 双模式 | 不维护两套系统，兼顾探索上限与合规交付，且支持随模型升级消融减负 | 策略配置与边界测试覆盖面需同时兼顾两种模式 |
| 初期用 Git 文件替代向量/图 RAG | 零向量库运维，人机共用一份文档，极易调试 | 表数量超过 50–100 张或业务黑话与列名差异大时召回下降 → 触发 Phase 3 接入混合 RAG |
| MetricFlow 作为可选插件而非强制底座 | 不受 9 种方言限制，支持 MySQL/ClickHouse/Doris 与自由即席分析 | 未启用 MetricFlow 时，复杂多表 Join 仍依赖表文档质量与护栏自愈 |
| 工具输出截断给模型（40 行 / 255 字符） | 稳定控制上下文长度与 Token 成本 | 若模型需要全量统计特征，必须引导其通过本地 DuckDB 写聚合 SQL 而非肉眼看明细 |
| 统一 Python 单栈 | 部署简单、LangGraph/`sqlglot`/DuckDB/MetricFlow 原生协同 | 高并发实时协同编辑等前端重交互能力需单独引入前端框架配合 |
