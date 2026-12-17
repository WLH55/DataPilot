# Cappy 26.4.0 深度架构调研：当 Data Agent 彻底复刻 Coding Agent 范式

> **调研基准**：`cappy-26.4.0-linux-x64` 逆向解包源码（`server.js` 799,345 行未混淆打包产物 + Python `cappy_core` / FastAPI 查询执行进程）与 32 章源码剖析记录  
> **核心标签**：`Context-as-Files` · `零向量库` · `ToolLoop + 外置硬停止条件` · `远程数仓 + 会话内存 DuckDB` · `工具双份输出` · `离线摩擦挖掘 PR`  
> **面向 DataPilot（Apache Doris + Google 产品数据）的核心启示**：用“Git 文件索引 + 本地内存 DuckDB 结果表 + 双份输出”解决 80% 的工程体验与跨表二次计算痛点，但必须补齐它缺失的 AST 业务口径护栏与独立证据判官。

---

## 1. 核心设计判断：为什么 Cappy 敢砍掉向量数据库和复杂编排图？

市面上绝大多数 Data Agent 起手就是一套重武器：Milvus 存表结构向量、Neo4j 存血缘图谱、LangGraph 画十几步状态机。

Cappy 26.4.0 反着来。扒开它的安装包，里面没有向量数据库，没有 Embedding 模型调用链，甚至连 Agent 主循环都没自己写，直接套了 Vercel AI SDK 的 `ToolLoopAgent`。整个产品的架构主线可以压缩成三句话：

- **知识交给文件**：所有表结构、指标口径、分析剧本写成 Markdown，放进每个项目自带的 Git 仓库里，人和模型读同一份文件。
- **判断交给模型**：分析路径不在代码里写死，模型像程序员在 Claude Code / Cursor 里查代码一样，用 `list`、`search`、`grep`、`read` 按需翻文档、调 SQL、看结果、再追查。
- **边界交给代码**：哪些表能查、哪些语句算写操作、连续报错几次必须停、给模型看多少行数据，全部由循环外面的确定性代码卡死。

```mermaid
flowchart LR
    subgraph K["知识层：Git 文件仓库 (人机共读)"]
        direction TB
        K1["playbooks/ 领域分析剧本"]
        K2["metrics/ 指标与维度定义"]
        K3["tables/ 数据库表结构快照"]
        K1 --> K2 --> K3
    end

    subgraph J["判断层：ToolLoopAgent 主循环"]
        direction TB
        P["JSX 动态组装 SystemPrompt<br/>注入目录 index.md 索引"]
        L["模型自主决策工具调用<br/>或委派 explore 只读子 Agent"]
        P --> L
    end

    subgraph B["边界层：外置确定性代码"]
        direction TB
        B1["5 类防停滞硬停止条件"]
        B2["warehouseTableAccess 表权限"]
        B3["SQL 只读守卫 + DuckDB 沙箱"]
        B4["双份输出: 40行给模型 / 全量给UI"]
    end

    K -->|"目录索引注入"| P
    L -->|"list / grep / read"| K
    B -->|"裁剪工具集 & 拦截越界调用"| L
```

这套思路非常讨巧：大模型在预训练阶段吃透了文件系统导航和 `ripgrep` 搜索，把业务数仓元数据映射成文件系统，直接复用了 Coding Agent 最成熟的底层能力，把检索基础设施的运维成本降到了零。

---

## 2. 运行时双进程拓扑与存储边界

Cappy 采用 **TypeScript 主服务 + Python 查询执行进程** 的双运行时架构，由单二进制启动器 `bin/cappy`（底层为 Bun 编译脚本）统一拉起并做心跳监督，任一子进程异常退出即联动停机。

```mermaid
flowchart TB
    subgraph Entry["接入层"]
        direction LR
        UI["Web SPA 前端<br/>React + ECharts + Yjs"]
        IM["6 类 IM 渠道<br/>Slack / Teams / 飞书等"]
        MCP_IN["外部 MCP 客户端"]
    end

    subgraph Core["主服务进程 (Bun + Fastify + tRPC :5005)"]
        direction LR
        AM["AgentManager<br/>回合预处理 · 压缩 · 循环"]
        GIT["内置 Git 仓库管理<br/>bare.git + read/write worktree"]
        DUCK["内存 DuckDB (:memory:)<br/>query_id 结果表 + 本地文件混查"]
    end

    subgraph Exec["隔离执行层"]
        direction LR
        PY["Python FastAPI 进程 (:8005)<br/>15 种数仓驱动 · SQL 校验 · MetricFlow 编译"]
        BOX["Boxlite 微型虚拟机<br/>/dev/kvm 隔离代码沙箱"]
    end

    DB[("应用库 SQLite / Postgres<br/>会话 · 消息 · 审计 · 权限")]
    WH[("远程企业数仓<br/>Snowflake / BigQuery / Postgres / Doris等")]

    Entry --> AM
    AM <--> DB
    AM -->|"只读读取"| GIT
    AM -->|"二次聚合"| DUCK
    AM -->|"127.0.0.1 内部密钥"| PY
    AM -->|"挂载只读上下文"| BOX
    PY --> WH
```

这里有三个非常老练的工程隔离细节：

1. **读写物理分离的内置 Git 工作树**：每个项目在 `data/projects/repos/<projectId>.git` 维护一个 bare 仓库，同时检出两份目录——人类协同编辑和 CLI `cappy sync` 走 `write-worktrees/<projectId>`，而 Agent 在线查资料永远只读 `read-worktrees/<projectId>`（同步时通过 `git reset --hard main` 原子刷新）。Agent 的 `write` 工具被严格限制在用户个人目录 `/home` 下，从根源上杜绝了模型在线改坏公共业务知识库。
2. **数据库驱动与 MetricFlow 收敛在 Python 侧**：TypeScript 生态的数仓驱动参差不齐，Cappy 把 FastAPI 进程绑死在 `127.0.0.1:8005`，只暴露 `/health`、`/execute_sql`、`/validate_sql` 和语义层编译四个内部接口。主进程管交互流式协议与权限，Python 进程管重连接与方言解析，职责切得很干净。
3. **回合生命周期与 HTTP 连接解耦**：前端 SSE 流断开时（例如用户关掉标签页或网络闪断），`agent-stream-disconnect.ts` 不会中止后端的 Agent 回合，而是后台把上游事件消费完并照常写入数据库；异常中断的工具片段统一经 `settleInterruptedToolParts` 标记为 `interrupted` / `output-error` 确定终态，用户刷新页面即可无缝续看。

---

## 3. 核心机制深度拆解

### 3.1 JSX 组件树动态拼装提示词：工具裁剪与规则联动

大多数开源项目的 System Prompt 是一坨几百行的静态模板字符串，工具关掉了，提示词里还在教模型怎么调这个工具，极易诱发幻觉调用。

Cappy 在服务端写了一个 35 行的轻量渲染器 `renderToMarkdown`，把整个 `SystemPrompt` 写成一棵 **JSX 组件树**（`apps/backend/src/components/ai/system-prompt.tsx`）：

```ts
// apps/backend/src/components/ai/system-prompt.tsx（概念性简化）
const hasTool = (name) => !toolNames || toolNames.includes(name);

return (
  <Block>
    <InstructionsBlock timezone={tz} />
    <HowCappyWorksBlock />
    {hasTool("write") && <PermanentStorageBlock />}
    {hasTool("execute_sql") && <LocalDatabaseBlock />}
    {semanticLayerMode && <SemanticLayerBlock mode={semanticLayerMode} />}
    {hasTool("display_chart") && <ChartAndMapRulesBlock mapsEnabled={hasTool("display_map")} />}
    <SqlQueryRulesBlock dialectRules={dialectSqlQueryRules} />
    <CitationsRulesBlock />
    {/* 动态上下文区：仅注入目录索引而非全量文档 */}
    <ProjectRulesBlock />
    <DirectoryIndexBlock dir="playbooks" />
    <DirectoryIndexBlock dir="metrics" />
    <DirectoryIndexBlock dir="tables" />
  </Block>
);
```

这套联动机制解决了提示词维护的顽疾：当管理员通过开关关掉地图工具 `display_map` 时，不仅 `ChartAndMapRulesBlock` 自动退化为纯图表规则，连 `report` 报表工具自身的 `description` 也会在装配末尾动态剔除 `<map>` 标签说明。**模型看到的规则永远与它手里真正握着的工具集严丝合缝。**

### 3.2 零向量库检索协议：`index.md` 导航 + `explore` 只读子 Agent

Cappy 是怎么在不建向量库的前提下让模型找对表和指标的？靠的是 **“强制查阅顺序 + 目录级摘要索引 + 子 Agent 替身搜寻”** 三步组合拳：

```text
 [System Prompt 尾部预注入]
   +-- Playbooks Index (index.md 或扫描 frontmatter 的 name + description)
   +-- Metrics Index   (指标名 + 一句话口径摘要 + 文件路径)
   +-- Tables Index    (tables/type=.../database=.../schema=.../table=xxx.md)
            |
            v  固定查阅铁律：先 playbooks/ -> 再 metrics/ -> 最后 tables/
   +--------+--------+
   | 目标路径已知？   |
   +--------+--------+
       是 /   \ 否（跨多表、口径散落、业务词模糊）
         v     v
  主 Agent     委派 `task(subagent_type="explore")`
  直接 `read`   * 独立上下文，不污染主对话窗口
               * 仅挂载 read / list / grep / search 四个只读工具
               * 硬上限 15 步，只返回命中的关键文件路径与字段摘要
```

此外，针对数仓元数据，CLI 工具 `cappy sync` 会连接目标库做探查，通过 5 套 Jinja2 模板（`columns`、`preview`、`profiling`、`query_history`、`ai_summary`）离线渲染出结构化的表文档。同时，主提示词第 9 节专门立了一条防坑死规矩：**“表文档里的统计数字只是过期的采样快照，严禁直接拿来回答用户，所有答案的数字必须来自本轮实际执行的 SQL 查询，并用 `<citation-number id="query_id" column="...">` 引用。”**

### 3.3 杀手级设计：远程数仓 + 会话内存 DuckDB (`duckdb_local`) + 双份输出

做过真实业务报表的工程师都知道，单条 SQL 往往搞不定复杂需求：有时要把数仓里两张不同粒度的聚合结果做比率关联，有时要把数仓查出来的数据跟运营临时发来的 Excel/CSV 目标表拼在一起算达成率，有时只是想在刚查出来的 5,000 行结果上换个维度排个 Top 10。

如果每次都重查远程数仓，既慢又费钱；如果把 5,000 行结果塞进 Prompt 让大模型心算，Token 瞬间爆炸还会算错。Cappy 的 `execute_sql` + `duckdb_local` 设计堪称教科书级解法：

```mermaid
sequenceDiagram
    participant LLM as 模型推理上下文
    participant Tool as execute_sql 工具层
    participant WH as 远程企业数仓
    participant DK as 本地内存 DuckDB (:memory:)
    participant UI as 前端浏览器

    LLM->>Tool: 1. execute_sql(database_id="prod_wh", sql="SELECT 渠道, 花费...")
    Tool->>WH: 执行远程聚合查询
    WH-->>Tool: 返回 3,200 行完整数据
    Tool->>Tool: 生成 query_a1b2c3d4 存入会话 queryResults
    Tool-->>LLM: toModelOutput 截断：仅返回前 40 行 (单格≤255字符) + 总行数提示
    Tool-->>UI: 结构化通道：推送全部 3,200 行供前端表格分页与图表渲染

    LLM->>Tool: 2. execute_sql(database_id="duckdb_local",<br/>sql="SELECT a.*, b.target FROM query_a1b2c3d4 a JOIN '/home/plan.csv' b...")
    Tool->>DK: 瞬间拉起 :memory: 实例，挂载 query_a1b2c3d4 表与受限文件目录
    DK-->>Tool: 毫秒级完成跨源二次 Join，生成 query_e5f6g7h8
    Tool->>DK: finally 立即销毁内存实例与临时目录
    Tool-->>LLM: 返回二次计算后的 Top 40 行摘要
```

源码里（`apps/backend/src/services/duckdb.service.ts`）对这个内存 DuckDB 做了三层严密防护：
1. **每次调用全新 `:memory:` 实例 + 临时目录**，`finally` 块严格按 `connection -> instance -> workspace` 销毁，零状态残留；
2. **三条 `SET` 语句锁死文件系统访问路径**（仅放行显式授权的 `/home` 与会话临时文件），并拦截 `COPY ... TO` 防止任意写盘逃逸；
3. **利用 DuckDB 原生 `json_serialize_sql` 解析 AST**：在结果集二次校验（`assertSafeQueryResultsSql`）中递归提取 `BASE_TABLE` 减去 `cte_map`，确保 SQL 只能引用白名单内的 `query_id` 表。

再配合 **工具双份输出（Dual Output）**——模型推理只看 40 行够写下一步 SQL 即可，前端拿全量数据喂给 `<chart query_id="...">` 渲染——彻底斩断了“查大表把上下文撑爆”的工程噩梦。

### 3.4 循环外置的 5 条防停滞纯函数（Stop Conditions）

自由工具循环最怕模型钻牛角尖（比如死磕一个报错列名反复调同一条 SQL）。Cappy 没有改写循环内核，只在 `stop-conditions.ts` 里写了 6 行常量和 5 个只读 `steps` 数组的纯函数：

| 停滞检测条件 | 源码阈值 | 工程意图 |
| :--- | :--- | :--- |
| `INTERACTIVE_MAX_STEPS` | `100` 步 | 单回合交互总步数硬顶 |
| `MAX_CONSECUTIVE_INVALID_STEPS` | 连续 `3` 步 | 模型连续吐出格式非法的工具参数时立即止损 |
| `MAX_TOOL_ERRORS_PER_TURN` | 单工具累计 `10` 次 | 防止模型在同一个挂掉的数据源或沙箱上无限试错 |
| `MAX_IDENTICAL_TOOL_CALLS_PER_TURN` | 重复 `3` 次 | 同一非只读工具传入一模一样的参数重复执行（`read`/`list`/`grep`/`search` 豁免） |
| `MAX_CONSECUTIVE_IDENTICAL_STEPS` | 连续 `3` 步 | 连续三步动作完全复读 |

### 3.5 MetricFlow 只当“无网编译器” + 三档语义层开关

当项目需要强指标管控时，Cappy 集成了 dbt `MetricFlow`，但写法非常克制（`cli/cappy_core/semantic_layer/metricflow.py`）：它实现了一个 `_CompileOnlySqlClient`，把 `query()`、`execute()`、`dry_run()` 三个方法全部直接 `raise NotImplementedError("Cappy executes the compiled SQL itself")`。

也就是说，**MetricFlow 永远拿不到数据库账号密码**，它只把 `(metrics, dimensions, where)` 编译成目标方言的 SQL 字符串，再扔回常规的 `execute_sql` 管道去过权限白名单。配合项目设置里的三档模式：
- `prioritized`（默认）：同时挂载 `execute_semantic_query` 与 `execute_sql`，提示词引导优先查已定义指标，未覆盖长尾再手写 SQL；
- `exclusive`（独占合规档）：直接把 `execute_sql` 替换成 `localOnlyExecuteSql`，**彻底封死模型对远程数仓手写 SQL 的通道**，远程取数 100% 只能调 MetricFlow 官方指标，本地 DuckDB 仍可做二次整理；
- `disabled`：仅保留文档，撤掉语义查询工具。

### 3.6 离线自进化：基于 90 天摩擦信号的上下文推荐（`context.recommendations`）

既然检索高度依赖人工维护的 Git 文档，文档过期或缺失怎么发现？Cappy 第 18 章实现了一个后台定时诊断任务（默认支持按天/周/月凌晨 3 点跑，单次上限 `40` 步）：

```mermaid
flowchart LR
    A["定时/手动触发<br/>回溯增量或 90 天窗口"] --> B["拉起受限诊断 Agent<br/>仅开放 read/grep/list/search<br/>+ query_app_db"]
    B --> C["查 6 张只读临时视图<br/>v_messages / v_analytics_event<br/>统计点踩、报错、重复纠正"]
    C --> D["指纹对账与差评聚类<br/>冲击阈值 IMPACT_FLOOR = 5"]
    D --> E["生成文档补丁 edit_file<br/>自动向关联 GitHub 仓库提 PR"]
```

最精妙的是 `query_app_db` 的安全隔离：它不让诊断 Agent 碰业务数仓，也不允许裸查应用库隐私表，而是先用 `node-sql-parser` 强制校验 SQL 只能引用 `v_messages`、`v_memories`、`v_llm_inference`、`v_mcp_call_log`、`v_project`、`v_analytics_event` 六张只读视图，并在数据库连接会话内动态创建带 `projectId` 过滤的临时表 `_scope`，保证跨租户零泄漏。

---

## 4. 同行评审挑刺（Peer Critique）：Cappy 源码暴露的四大硬伤

静态啃完源码，不能只看它优雅的一面。站在企业级生产落地的视角，Cappy 26.4.0 有四处非常扎眼的短板：

1. **缺乏业务语义级护栏与独立证据判官（最大安全隐患）**
   - `sql-filter.ts` 里的 `isReadOnlySqlQuery` 只做正则剥注释与 `WITH` 括号深度扫描，确认主语句是 `SELECT` 且用户有表级权限（`warehouseTableAccess`）就放行。
   - **后果**：如果模型漏写了日期分区条件把数仓扫爆、多表 Join 发生 `N:M` 扇出导致营收翻了 5 倍、或者直接对 `ROAS` 做 `AVG(roas)`，只要 SQL 语法合法不报错，Cappy 会毫不犹豫地把错得离谱的数字包装成精美图表发给老板。
2. **MetricFlow 方言残缺，原生不支持 Apache Doris / ClickHouse / MySQL**
   - `METRICFLOW_DIALECTS` 写死了只有 `athena`、`bigquery`、`databricks`、`duckdb`、`postgres`、`redshift`、`snowflake`、`trino` 八种渲染器。如果你的主数仓是 **Apache Doris**，`exclusive` 语义独占模式直接报错不可用。
3. **大规模表空间的检索天花板与中文 Token 估算缺陷**
   - 当数仓表膨胀到几百上千张、或者业务部门满嘴行业黑话与物理列名毫无字面重合时，单靠 `index.md + grep` 会频繁漏召回或消耗大量 `explore` 子 Agent 步数。
   - 源码里计算上下文压缩阈值的 Token 估算直接用 `字符长度 / 4`，在全中文对话与中文表注释场景下会严重低估 Token 占用，导致上下文压缩触发滞后甚至超窗报错。
4. **版本迁移期的“三方目录分裂症”**
   - 逆向对照发现：官网文档写的是 `RULES.md` + `databases/`；Python CLI `cappy init` 实际生成的是 `RULES.md` + `tables/` + `agent/skills/`；但后端 `server.js` 拼装系统提示词时只认根目录的 **`agent.md`**（第 445,357 行）和 **`/playbooks`**！按官方 CLI 初始化出来的 `RULES.md` 根本不会被自动注入 System Prompt，只能赌模型自己去根目录 `list` 发现——这也提醒我们：自己做开源项目时，**CLI 脚手架、运行时加载器与文档必须由同一份 Schema 契约驱动并进 CI 校验**。

---

## 5. 给 DataPilot（Doris + Google 产品数据场景）的吸收清单

| Cappy 设计模块 | DataPilot 决策 | 在 Python + Doris 栈中的落地改造方案 |
| :--- | :--- | :--- |
| **Git 文件即上下文 (`index.md` + 文件工具)** | **全盘吸收并升级** | 初期零向量库启动，用单一 Pydantic Schema 统一目录约定（根治 Cappy 三方不一致），表破百张再按需挂混合检索插件 |
| **会话内存 DuckDB (`duckdb_local` + `query_id`)** | **核心必选** | Doris 负责亿级 Google 事件流按分区粗筛聚合，结果集自动注册进进程内 `:memory:` DuckDB，支持多结果集与本地 CSV 排期表毫秒级二次 Join |
| **工具双份输出 (`toModelOutput` 40行 / 全量 UI)** | **原样移植** | LangGraph 工具返回 `(llm_summary, ui_artifact)` 二元组，彻底防爆大模型上下文 |
| **5 类纯函数防停滞停止条件 + 断线后台落盘** | **原样移植** | 作为 LangGraph 条件边守卫；SSE 断连不杀后台 Task，统一做 `interrupted` 终态归一 |
| **组件化条件提示词 (`hasTool` 动态裁剪)** | **吸收思想** | 用 Python 纯函数组件拼装 System Prompt，工具开关关闭时同步抹除对应规则描述 |
| **正则 SQL 只读校验 + MetricFlow 绑定** | **放弃，重构升级** | 改用 `sqlglot(dialect="doris")` 做 AST 级只读、分区键强制裁剪、非可加比率拦截与 `EXPLAIN` 成本护栏，摆脱 MetricFlow 无 Doris 方言的限制 |
| **离线 90 天摩擦挖掘提 Git PR** | **吸收进 Phase 2** | 复用只读审计视图思路，定期聚类报错与人工纠偏并生成候选口径/剧本 PR，但合入前必须增加黄金评测集回归门禁 |
