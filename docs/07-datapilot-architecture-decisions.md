# DataPilot 架构决策记录（ADR — Architecture Decision Records）

> **文档说明**：本文完整沉淀 DataPilot 整体架构设计构思过程（涵盖多轮第一性原理深度访谈、独立同行评审 Peer Critique 暴露的 P0 硬伤，以及反过度设计裁剪）中敲定的 **10 项核心架构决策（ADR-01 ~ ADR-10）**，用于保留“为什么这么选、放弃了什么、有哪些红线与约束”的长期组织记忆。  
> **关联架构文档**：[06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md)  
> **记录日期**：2026-12-18

---

## 决策总览索引

| 编号 | 决策主题 | 所属层级 | 最终定案（一句话总结） |
| :--- | :--- | :---: | :--- |
| **ADR-01** | 多角色权限、账号模型与安全隔离 | 全局 / L2 / L7 | 两层账号解耦（数据源只读服务号 + 应用层员工角色）+ 部门/角色级 RBAC/RLS + 务实两档隐私 |
| **ADR-02** | 系统元数据底座与语义检索存储 | L1 / 基础设施 | 单套轻量 PostgreSQL 17（`pgvector`+`pg_trgm`）一库多用，零 Neo4j/Milvus/MinIO/ClickHouse |
| **ADR-03** | 多引擎执行与无状态 DuckDB 状态外置 | L2 | 可插拔只读 `WarehouseAdapter` + 不可变 Zstd Parquet 落盘 + 现拉现毁 `:memory:` DuckDB + 双份输出 |
| **ADR-04** | 语义层冷启动、治理与零硬编码原则 | L1 | 轻量起草（读真实建表主键、去 8B Reranker）+ Web 认证台 + 跨层对账 + 业务规则纯配置不写死代码 |
| **ADR-05** | SQL 确定性护栏与数字防幻觉门禁 | L2 / L3 | 90% 通用 `sqlglot` AST（子查询包裹 RLS + 顶层分区 + 三态可加性/扇出）+ 10% Adapter 预检 + 全量 0-Token 数字溯源 |
| **ADR-06** | Agent 拓扑、核心循环与设计模式 | L3 | 单主大脑 + 3 类按需隔离专用子体（不做多角色群聊）；极简业务无关 ReAct 内核 + `HarnessPolicy` 双模 + 三层解耦 |
| **ADR-07** | 上下文预算、三层记忆与过期治理 | L3 | 总窗口 Token 预算与单次观测上限分离；显式确认制三层可控记忆 + 4 类分类过期失效 |
| **ADR-08** | 按需容器沙箱与声明式图表 Skill 体系 | L3 / L7 | 90% 查询不启沙箱，复杂统计按需调无网容器池；纯数据 `ChartSpec` 防 XSS + 图表资格矩阵 + 0ms 秒切 + Skill 热维护 |
| **ADR-09** | 标准 OTel 可观测、防泄漏评估与受控进化 | L4 / L5 / L6 | 标准 OpenTelemetry 接口默认复用 PG+Prometheus（可插拔 Langfuse）；`dev/heldout` 隔离黄金集；单次纠偏绝不自动改全局 |
| **ADR-10** | 全渠道交互形态与四角色模型网关 | L7 / 基础设施 | Web 双栏主工作台 + IM 办公入口 + 只读 MCP Server；统一 OpenAI 兼容网关四角色路由（云端/私有随时热切） |

---

## ADR-01：多角色权限、两层账号模型与务实隐私边界

- **背景与问题**：企业内部包含投放运营、产品、管理层与数据分析师等多类角色，不同部门数据域与看数习惯不同；同时需要明确“DBA 分配的 MySQL/Doris 数据库账号”与“系统登录员工账号”的关系，以及隐私脱敏做到什么程度不过度。
- **考虑过的备选方案**：
  1. 全员共享单一只读视角（放弃：无法满足跨部门数据权限隔离与管理层合规要求）。
  2. 为每个员工单独建 MySQL/Doris 数仓账号（放弃：DBA 维护入转离权限成本不可承受）。
  3. 对 `user_id`/`order_id` 等业务 ID 做会话级临时密钥 HMAC 哈希假名化（放弃：过度设计；业务排查异常订单时本身需要核对 ID，且 DWD/DWS 分析表大多已前置清洗明文 PII）。
- **最终决策**：
  1. **两层账号解耦**：底层由管理员在后台配置 DBA 分配的只读服务账号（全局或分业务域）；应用层员工通过企业 SSO/IM 登录并绑定部门/角色。
  2. **分级隔离**：RBAC 表/列权限 + 业务域行级权限（RLS）+ 部门级看数偏好隔离（企业共享口径，部门独立偏好）。
  3. **务实两档隐私**：普通内部业务主键（`user_id`/`order_id`/`campaign_id`）正常查询连表；仅真正的高敏明文列（手机号、邮箱、真实姓名、支付凭证等）标记 `is_pii: true`，在执行前禁止选出明文给大模型或展示前脱敏。
- **影响与红线**：既然底层复用只读服务账号，数据层的 AST RLS/CLS 护栏就成为安全生命线，严禁任何请求绕过护栏直连数仓。

---

## ADR-02：系统元数据底座选择单套轻量 PostgreSQL 17（一库多用）

- **背景与问题**：除只读对接业务数仓（Doris + MySQL）外，DataPilot 自身需要存储用户/权限、对话历史、LangGraph 断点状态、审计日志与语义检索索引。需权衡“复用公司现有 MySQL + 嵌入式 DuckDB 检索”vs“引入独立轻量 PostgreSQL”vs“引入 Neo4j + Milvus”。
- **考虑过的备选方案**：
  1. 用 DuckDB 充当系统应用数据库（放弃：DuckDB 是嵌入式单写锁 OLAP 引擎，不支持高并发多用户写入与多实例水平扩展）。
  2. 复用现有 MySQL + 嵌入式只读 DuckDB 索引（可行，但 LangGraph 官方 Checkpointer 等主流 AI 生态对 PG 最原生，需额外适配）。
  3. 独立部署 Neo4j 图库 + Milvus 向量库（放弃：对中小研发团队运维与双写一致性负担过重）。
- **最终决策**：独立部署**单套轻量 PostgreSQL 17（启用 `pgvector` `halfvec` + `pg_trgm`）**一库全包应用业务库、RBAC/RLS、LangGraph 原生 `AsyncPostgresSaver`、合规审计表、OTel Trace 表与语义混合检索索引；进程内嵌入式 DuckDB 专注查数后的二次计算。
- **影响与约束**：语义检索集合按物理表隔离（参考 NVIDIA 5 集合思路），防止高频增长的日志/对话淹没低频核心指标。

---

## ADR-03：多引擎执行、状态外置 Parquet 与无状态瞬时 DuckDB

- **背景与问题**：业务数仓同时包含 Apache Doris（大数据主仓）与 MySQL（业务/配置小表），且存在跨源关联、双事实表分开聚合算比率、以及与临时上传 CSV 拼表需求。同行评审暴露出关键隐患：若把中间结果常驻在某进程内存的 `:memory:` DuckDB 中，会与 PG 断点续传和多 Worker 扩容发生物理断裂且引发 OOM。
- **考虑过的备选方案**：
  1. 全量下推 Doris JDBC External Catalog 联邦查询（放弃：存在把线上核心交易 MySQL 拖死的风险，且无法优雅合并用户临时 CSV）。
  2. 纯 Python 沙箱用 Pandas 做全部二次关联（放弃：LLM 写 DuckDB SQL 远比 Pandas 多表 merge 更稳更快，且免去每次起容器开销）。
  3. 引入独立 MinIO/OSS 集群专门存 Parquet 中间结果（放弃：引入多余运维组件）。
- **最终决策**：
  1. 可插拔只读 `WarehouseAdapter`（首批实现 Apache Doris 与 MySQL，统一只读与超时封装），并拉黑 Doris 侧指向在线库的 `mysql_catalog.*` 外部联邦表。
  2. **计算瞬时化、状态外置化**：每次 SQL 返回的全量结果立即落盘为不可变 Zstd Parquet（单机存本地挂载目录 `/data/query_results/`，多机集群存已有 PG 或公司共享盘，**零新增 MinIO**）；PG State 仅存轻量 `DataObjectMeta`（血缘 + URI + Schema + 行数）。
  3. `run_duckdb_sql` 彻底无状态：每次调用现拉现毁 `:memory:` 实例（限制内存与外部路径访问），将所需 `obj_id` 挂为临时视图算完即销毁。
  4. 工具双份输出：喂给 LLM 最多前 40 行摘要（防爆上下文），全量 Parquet 供给前端、DuckDB 与沙箱。

---

## ADR-04：语义层冷启动、治理台与「业务规则零硬编码」原则

- **背景与问题**：公司有专职数仓工程师负责 ETL 清洗与建模，DataPilot 专注对接已清洗数仓表。需要决定语义层的冷启动方式、维护方式，以及像“Google D7 归因 7 天成熟期、MySQL 当前快照表禁查历史、多币种、时区”等垂直业务坑点该放代码还是放配置。
- **考虑过的备选方案**：
  1. 纯 GitOps 手写 YAML（放弃：业务 Owner 与分析师不懂 Git，无法参与黑话与事件维护）。
  2. 照搬 NVIDIA 全套自动编译器（含 8B Reranker 与复杂遗留库图族消歧）（放弃：有专职数仓团队管干净表，无需额外运维 8B Reranker）。
  3. 在内核代码里专门写死 `maturity_window_days`、`temporal_type`、`timezone`、`prevent_naked_sum` 4 个特化字段与对应 `if` 逻辑（放弃：用户明确指出这实质上仍是将业务细则硬编码进内核，违背核心业务无关原则）。
- **最终决策**：
  1. **轻量起草 + Web 认证台 + 版本快照**：自动读取 Doris `SHOW CREATE TABLE` 真实复合主键与 MySQL 主键（不单靠 1,000 行顺序采样猜主键）并抽样补齐枚举/格式，输出初稿由 Owner 在 Web 治理台点 `Certified` 盖章，支持导出 YAML 备份；辅以结构指纹漂移报警与每周跨层 `routes[]`（DWD vs DWS）数值对账。
  2. **业务事件轻量自动旁路**：除人工录入外，对接发版 Webhook、变更日志表、节假日 API 与 IM `/event` 快捷录入，防事件表沦为空壳。
  3. **业务坑点 100% 配置化不写死代码**：归因延迟、快照表使用禁忌、时区与币种约束等全部作为通用自然语言 `business_rules` / `usage_notes` 维护在语义层，由 AI 按需召回遵守；仅在某类规则反复失守时才用通用声明式约束补强。

---

## ADR-05：90% 通用 `sqlglot` AST 硬护栏 + 10% Adapter 预检 + 全量 0-Token 数字溯源

- **背景与问题**：防止 AI 写坏 SQL 破坏数据安全、扫爆 Doris 集群、在多表 Join 或半可加指标上静默算错，以及在日常快路径文字总结时出现数字幻觉。同行评审指出简单向 `WHERE` 拼 `AND` 会被 `OR/CTE/UNION` 穿透，且 Doris `EXPLAIN` 不输出 BigQuery 式的扫描字节数。
- **考虑过的备选方案**：
  1. 仅用正则校验 `SELECT` + 靠 System Prompt 嘱咐大模型注意口径（放弃：正则极易绕过，Prompt 堆规则反而降准确率）。
  2. 核心指标独占模式（彻底禁止 AI 写自由 SQL，类似 MetricFlow exclusive）（放弃：MetricFlow 原生不支持 Doris，且会堵死长尾异动下钻探索）。
  3. 按每个数据库引擎分别重写整套护栏代码（放弃：维护成本高、逻辑重复）。
- **最终决策**：
  1. **90% 通用 AST 护栏（`sqlglot[c]` 一套代码通吃 Doris/MySQL/DuckDB）**：① 只读与语法闸；② `Not-in-View` 视野门禁 + 禁止列全子句前置封锁 + **子查询包裹替换（Subquery Wrapping）式 RLS 注入**（把物理 `exp.Table` 替换为 `(SELECT <允许列> FROM tbl WHERE <RLS>) AS alias`，100% 免疫 `OR/CTE/UNION/LEFT JOIN`）；③ 顶层 `AND` 裸列分区裁剪闸（禁套函数/禁入 `OR`）；④ 三态可加性（`additive`/`semi_additive` 禁沿时间 `SUM`/`non_additive` 禁 `AVG`）+ 双事实表 Chasm Trap 强制 CTE 预聚合。
  2. **10% 引擎专属小插件（封装在 `WarehouseAdapter.check_cost(sql)`）**：`DorisAdapter` 解析原生 `EXPLAIN` 命中分区数与禁无条件 `NESTED LOOP JOIN`，并配合 Doris `Workload Group` 资源隔离与 `query_timeout`；`MySQLAdapter` 解析 `EXPLAIN FORMAT=JSON` 拦截全表扫。
  3. **缓存与防幻觉门禁**：SQL 缓存只存 SQL 不存结果，Key 绑定 `rls_policy_hash + semantic_version` 且命中必重过护栏；**0-Token `answer_numbers` 数字溯源核查（~10ms）全量覆盖 `FastPolicy` 与 `DeepPolicy`**；局部重写 ≤ 3 次不过则 `Fail-Closed` 诚实拒答。

---

## ADR-06：单主大脑拓扑 + 极简业务无关 ReAct 内核 + 六大组合模式

- **背景与问题**：明确是否需要多 Agent（Multi-Agent）架构、核心循环如何与业务逻辑彻底解耦，以及如何兼顾 10~20s 即时问数与 1~5min 深度归因分析报告。
- **考虑过的备选方案**：
  1. 拟人化多角色 Multi-Agent（产品 Agent → SQL Agent → 分析 Agent → 画图 Agent 串行传话）（放弃：上下文损耗严重、可靠性沿链路连乘暴跌、延迟/Token 翻倍、断点续传地狱级复杂）。
  2. 全链路固定步骤 DAG 流水线（Agentic BI 模式）（放弃：无法支持“看一步数据再追查下一步”的开放式多跳异动归因）。
  3. 把每个指标、每种图表模板都注册成独立 Tool（放弃：工具膨胀至几十上百个会导致模型选工具准确率崩塌）。
- **最终决策**：
  1. **单主大脑 + 最多 3 类按需隔离专用子体**：唯一 `Core Orchestrator` 统筹全局；仅在需要隔离盲区/噪音或并行提速时派生无状态子体——① 独立裁判 `Self-Judge`（仅深度报告 Post-Hook）；② 只读 `Explore`（大规模表空间按需）；③ `Parallel Worker`（仅多板块专题长报告，隔离命名空间 `w{idx}_obj_{n}` + 共享 `RunBudget` + DW 并发信号量 ≤ 3）。
  2. **极简内核 + `HarnessPolicy` 双模**：基于 LangGraph + `AsyncPostgresSaver` 运行统一零业务逻辑 ReAct 内核（前置 `check_answerable` 预检、动态 `PromptComposer`、恢复时 `reconcile_dangling_tool_calls()` 防 HTTP 400 锁死、5 类外置硬刹车）；通过切换 `FastPolicy`（12 步上限、无大模型裁判、必过 0-Token 数字核查）与 `DeepPolicy`（25 步上限、大纲 HITL、独立 `Self-Judge`）覆盖快/慢双场景。
  3. **三层解耦扩展**：固定 7~8 个通用原子 Tools + 热插拔 Skills（图表模板 Skill + 分析方法 SOP）+ 数据驱动语义层。
  4. **六大组合设计模式**：Routing + Guardrailed ReAct + Plan-and-Execute/HITL + Progressive Disclosure + CodeAct/Data-Native + Evaluator–Optimizer（+ 可选 Orchestrator–Workers）。

---

## ADR-07：上下文双层预算与显式可控三层记忆

- **背景与问题**：如何在多表、多指标、多轮追问下防止召回信息过多导致上下文混乱，以及如何处理跨会话记忆的“幽灵口径”与业务变化导致的记忆过期。
- **考虑过的备选方案**：
  1. 全自动隐式提取长期记忆图谱（类似 Mem0）（放弃：容易把某次临时过滤条件静默记成长期规则，日后悄无声息算错全局数）。
  2. 无跨会话个人/部门偏好记忆（放弃：投放、产品、管理层反复重复相同的默认拆解维度，交互体验差）。
  3. 将 8,000 字符作为总上下文上限（评审纠正：8,000 字符仅应为单次工具观测输出上限，否则核心口径规则会被误截断）。
- **最终决策**：
  1. **双层硬预算**：总上下文按真实中文 Tokenizer 计 Token（保护核心语义/口径桶永不先裁，超 60% 折叠早期试错、无损保留存活 `DataObject` 血缘）；单次工具输出上限 8,000 字符 / 40 行，`retrieve_context` 单次打包返回。
  2. **显式可控三层记忆 + 严格冲突优先级**：`权限红线 > 企业认证口径 > 本次指令 > 个人确认偏好 > 部门默认偏好`。个人/部门偏好须经「AI 提议 + 用户点确认」生效，界面可见可随时开关；企业口径纠偏严禁进入个人记忆。
  3. **4 类分类过期**：Parquet `DataObject` TTL + 跨天标脏；偏好冲突 `superseded` 覆盖 + 90 天冷门休眠；指标/Few-shot/缓存强绑定版本与字段指纹一键联动失效；业务事件按查询时间窗硬过滤。

---

## ADR-08：按需触发的容器沙箱 + 纯数据声明式 ECharts 图表体系

- **背景与问题**：需要安全执行 AI 生成的开放式 Python 统计/归因分析代码，同时实现“内置可热维护的专业图表模板 Skill + 用户前端自由切换图表”。
- **考虑过的备选方案**：
  1. 彻底砍掉容器沙箱，只保留提前写死的“白名单统计算子注册表”（放弃：用户明确指出开放式分析需求不固定，写死算子无法覆盖长尾自定义分析）。
  2. 每次查询都经过容器沙箱并用 Matplotlib/Plotly 输出静态图（放弃：常规查询白白增加容器延迟，且用户切换图表每次都要重调 LLM 重跑代码，样式不统一）。
  3. 让 AI 直接输出包含 `formatter: function(){}` 的原生 ECharts `option` 字符串（放弃：存在严重前端存储型 XSS 风险与 JSON 语法崩溃风险）。
- **最终决策**：
  1. **按需无网络容器沙箱池**：预热 Docker/K8s 无网络容器池（可选 gVisor），只读挂载 Parquet、限资源超时；**90% 日常查询仅走 Doris/MySQL + DuckDB SQL 不启动沙箱**，仅当 AI 判断需要自定义 Python 分析时主动调用 `run_python_sandbox`。未来高频算法可封装工具函数预装进沙箱镜像供 `import`。
  2. **计算与渲染解耦 + 图表资格矩阵**：AI 仅输出经 Pydantic 校验的**纯数据 `ChartSpec`**（严禁 JS 函数），前端安全渲染器组装 ECharts；前端依据列类型与三态可加性维护**图表资格矩阵**（防把留存率切进饼图/堆叠图），合法常规图表复用前端 `query_id` 数据 **0ms 瞬切**；专业分析图表模板作为热更新 Skill（`skill.md` + 纯 JSON 渲染模板映射）随时维护。

---

## ADR-09：标准 OpenTelemetry 可观测、防泄漏三层评估与受控进化闭环

- **背景与问题**：实现全链路可观测、可量化评估与持续资产沉淀，同时避免可观测组件本身比业务系统还重，以及防止线上脏 SQL 污染全局知识库或评估集数据泄漏。
- **考虑过的备选方案**：
  1. 强绑定私有化 Langfuse v3 全家桶（放弃作为强耦合前置：Langfuse v3 背后需额外运维 ClickHouse + Redis + S3/MinIO + PG，与极简运维目标冲突）。
  2. 线上用户点赞或改对后的 SQL 自动写入全局 Few-shot 池（放弃：语法跑通不代表口径无误，极易导致脏 SQL 自我繁殖污染后续回答）。
- **最终决策**：
  1. **Layer 4（标准 OTel 接口优先）**：全链路按 OpenTelemetry GenAI 规范埋点；默认直接复用**已有 PostgreSQL（Trace 表 + 合规审计表）+ Prometheus + `structlog`**，零新增重型中间件；未来随时可通过 OTLP Exporter 零代码切换对接 Langfuse / Jaeger / Tempo。
  2. **Layer 5（防泄漏三层黄金集）**：基于 `pytest -m eval` 严格隔离 `dev_tuning`（允许沉淀资产）与 `heldout_golden`（绝对盲测）；包含 L1 确定性 SQL 结果集比对（输出 `fixed/broke` 逐题翻转账本与 5% 失败门禁）、L2 安全/护栏红队、L3 数字零幻觉与独立校准后 `Self-Judge` 报告审查。
  3. **Layer 6（受控进化）**：严守「单次纠偏 ≠ 自动改全局」，离线摩擦聚类生成 4 类候选提案，必须经 Owner 审批 + `heldout_golden` 回归确认无退化后才版本化发布，支持一键回滚。

---

## ADR-10：全渠道交互形态与统一四角色模型路由

- **背景与问题**：平衡深度分析交互体验、企业日常办公触达、内部多 Agent 复用以及大模型效果/成本/合规切换弹性。
- **考虑过的备选方案**：
  1. 仅做纯 IM 机器人交互（放弃：难以承载复杂交互式报告、0ms 自由切图、多轮血缘局部刷新与治理后台）。
  2. 强绑定单一云端闭源模型或一步到位全量纯内网自建 GPU 集群（放弃：前者缺乏合规热切退路，后者初期硬件成本高且复杂归因推理上限受限）。
- **最终决策**：
  1. **全渠道交互**：以 **Web 双栏工作台**（左侧对话+执行进度+SQL/口径/偏好透明查看；右侧交互报告画布+0ms 切图+数字点击溯源+导出+一键纠偏）为主阵地，辅以 **IM 办公入口**（轻问数与播报卡片跳转 Web）与 **无状态 OAuth 只读 MCP Server**。
  2. **统一 OpenAI 兼容模型网关 + 四角色解耦路由**：抽象 `Reasoning` / `Fast` / `Embedding` / `Judge` 四个独立角色，配合前置 PII 拦截与 40 行截断默认调用云端旗舰/轻量模型组合，同时保留按角色或敏感业务域随时无缝热切至内网私有模型（vLLM/SGLang）的架构能力。
