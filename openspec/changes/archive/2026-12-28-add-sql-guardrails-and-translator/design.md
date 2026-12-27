## Context

Spec 1–3 已建成完整的语义层治理闭环与关口 1（`SemanticRetriever` 负责单模块锁定、权限裁剪、漂移隔离与混合检索，产出 `RetrievalResult` / `TableExpandResult` 与 `VisibilityWhitelist`）。当前数仓只读适配器（`DorisAdapter` / `MySQLAdapter`）已提供只读会话隔离、`validate_readonly_view_sql()` 与行数截断的 `fetch_rows()`，但仍缺少：
1. **关口 2**：面向 AI 生成 SQL 的 5 道硬安全门禁（只读、视野/列封锁 + RLS 纯净子查询改写、顶层裸列分区裁剪、三态可加性 + 防翻倍/黄标探索预聚合静态检查、引擎专属 `EXPLAIN` 物理成本预检）；
2. **关口 3**：面向前端与 AI 的后置脱敏与前厅确定性中文翻译器（原列回溯、枚举与 `unit` 格式化、绿/黄双标、水位线/回溯期提醒与 0 行拼写建议）。

强约束条件：
- `tests/unit/test_architecture_boundaries.py` 强制约束 `src/datapilot/data/guardrails/` **严禁导入 `datapilot.data.adapters`/`pymysql`/`aiomysql`/`psycopg`**，且**严禁出现与 `"doris"`/`"mysql"` 字面量的比较或 `match/case` 分支**；
- `src/datapilot/data/guardrails/` 与 `src/datapilot/data/adapters/` 均属于 `.github/risk-rules.json` 定义的 `risk:red` 安全红区；
- 复用已安装的 `sqlglot[c]>=30.41.0` 与 Python 标准库，零新增外部依赖、零新增数据库表或迁移。

## Goals / Non-Goals

**Goals:**
- 以纯离线、引擎无关的方式在 `src/datapilot/data/guardrails/` 实现完整的关口 2（前 4 道 AST 硬门禁 + RLS/逻辑视图改写）与关口 3（脱敏 + 前厅双轨确定性翻译器）；
- 以可插拔方式在 `WarehouseAdapter`（`DorisAdapter` / `MySQLAdapter`）中实现第 5 道 `EXPLAIN` 物理成本预检；
- 在 `src/datapilot/data/executor.py` 提供统一编排入口 `SafeQueryExecutor`，打通 1→2→3→4 全链路并输出审计元数据与结构漂移信号；
- 在 `python -m datapilot.semantic` 增加 `check-sql` 与 `run-sql` 本地调试命令，方便离线验证与实库联调。

**Non-Goals:**
- 不实现不可变 Parquet 落盘与瞬时 `:memory:` DuckDB 跨源拼表（归后续 Layer 2 计算引擎）；
- 不实现 AI 写完文字分析后的 0-Token `answer_numbers` 数字溯源核对（归 Layer 3 Agent 输出门禁）；
- 不实现 0 行结果在线多步发 SQL 谓词探针（仅做离线 `difflib` 编码词典拼写建议）；
- 不改变语义资产数据库表结构，不为 `TableAsset` 增加额外高风险表锁字段。

## Decisions

### Decision 1: 严格三模块解耦布局（守住零引擎分支红线）
- **方案**：
  - `src/datapilot/data/guardrails/`（`models.py`、`sql_guardrail.py`、`translator.py`、`__init__.py`）：纯内存、纯同步、100% 引擎无关。只依赖 `sqlglot`、`datapilot.semantic.assets` / `retriever`（纯数据模型）和标准库；通过入参 `dialect: str`（如透传自调用方或默认 `"mysql"`）驱动 `sqlglot.parse(..., read=dialect)` 与 `.sql(dialect=dialect)`，内部绝不判断或出现 `"doris"`/`"mysql"` 字面量分支。
  - `src/datapilot/data/adapters/`（`base.py`、`doris.py`、`mysql.py`）：承载 10% 引擎专属物理成本预检 `check_cost(sql, config=..., *, single_row_cross_join_safe=...) -> CostCheckResult`。
  - `src/datapilot/data/executor.py`：唯一轻量胶水层，定义 `SafeQueryExecutor`，从 `adapter.engine_type` 透传 `dialect` 给 `SqlGuardrail`，再调 `adapter.check_cost()` → `adapter.fetch_rows()` → `ResultTranslator`。
- **备选方案与取舍**：若在 `guardrails/` 内直接调 `WarehouseAdapter`，会违反架构边界单测并让 AST 护栏耦死网络 I/O；拆出 `executor.py` 后，AST 护栏与前厅翻译器完全离线、微秒级可测，且边界单测天然全绿。

### Decision 2: 两阶段 AST 处理流水线（先在原始 AST 校验与提取血缘，最后一步统一改写）
- **方案**：`SqlGuardrail.validate_and_rewrite()` 在原始 AST 上严格按顺序执行：
  1. **只读语法与星号检查**（单语句 `SELECT`/`UNION`、禁写节点/可执行注释/Hint/危险函数/表值函数/外部 Catalog、禁 `SELECT *`/`t.*` 保留 `COUNT(*)`）；
  2. **表名解析与视野/漂移白名单校验**：使用 `sqlglot.optimizer.scope.build_scope` 遍历每个查询作用域，识别物理表引用（跳过指向外层 CTE 的表名），按精确 `db.table` 优先、短表名 `table` 兜底映射到 `GuardrailContext` 中的唯一 `table_ref`（同一模块若出现跨数据源重名短表名且 SQL 未带库名限定时，显式拦截要求限定库名；查不到即 `Not-in-View` 拦截；命中 `blocked_assets` 即阻断）；
  3. **列封锁（全子句）、列血缘采集与输出列分析**：在所有子句（`SELECT`/`WHERE`/`GROUP BY`/`HAVING`/`ORDER BY`/`ON`/窗口函数/子查询）中解析 `exp.Column` 并绑定到所属表（单表无前缀时归属该表，多表无前缀时若唯一归属某可见表则归属该表，若涉及任一可见表的禁止列/漂移列则立即拦截；多表重名列未限定表别名时报错消歧）。同步为最外层每个 `SELECT` 投影项记录 `ColumnLineage`（输出别名、是否命中官方指标代号、是否单物理列直出、所有引用的源 `(table_ref, column_name)` 集合、以及是否命中任意 `masked` 列）；
  4. **顶层裸列分区裁剪与跨度计算**：对每个引用了 `partition_column` 非空表的查询作用域，递归拆解该作用域 `WHERE`（及内连接 `ON`）的顶层 `AND` 合取子句，核对是否包含目标表该分区列的裸列比较（左/右侧一侧为裸 `exp.Column`，另一侧为常量日期、`IN` 常量列表或标准相对日期表达式如 `CURRENT_DATE() - INTERVAL N DAY` / `DATE_SUB(...)`；若分区列位于函数/算术节点内部或位于 `OR` 子树内则视为无效）。对静态可解析的上下界计算跨度并与 `max_partition_span_days`（默认 `366`）比对；仅下界时按该表 `timezone` 当日日期作为有效上界；仅上界无下界直接拦截；同时记录每张表的查询日期区间 `QueryDateRange` 供关口 3 水位线/回溯期对比使用；
  5. **三态可加性、指标路线与防翻倍/黄标预聚合检查**：
     - 扫描所有聚合调用（`exp.Avg`、`exp.Sum`）：若入参血缘指向 `non_additive` 列或官方非可加指标，直接拦截；若 `SUM` 入参指向 `semi_additive` 列或指标，除非当前作用域已将表分区列固定为单日等值过滤或 `GROUP BY` 包含分区日期列，否则拦截；
     - 若最外层某投影列别名精确匹配当前模块已登记 `SingleMetricAsset.code`，校验该查询（或对应子句）引用的物理表落在 `metric.routes[].table_ref` 内，且未同时关联同一指标的两条不同 `routes[]` 表；
     - 遍历每个作用域内所有 `JOIN` 边（以及多表逗号隐式连接）：
       - 隐式多表无 `ON` 或 `CROSS JOIN`：先判定是否存在一侧明显为单行标量来源（无 `GROUP BY` 且含聚合函数、或 `LIMIT 1`）；若是则记 `single_row_cross_join_safe=True` 放行，否则直接拦截无条件笛卡尔积；
       - 常规 `JOIN`：抽取等值 `ON` 列对集合，尝试匹配 `GuardrailContext.joins` 中对应方向（或对称 `one_to_one`）的已登记 `JoinAsset`（若有 `extra_condition`，校验 `ON` 或内连接 `WHERE` 中包含其等价语义条件）：
         - 命中安全边（`one_to_one` 或 `left -> right` 对齐的 `many_to_one`）：绿标放行；
         - 命中反向 `many_to_one`、`one_to_many` 或 `many_to_many`：要求多行侧（`many_to_many` 要求两侧）已按当前 `ON` 连接键（子集）预聚合到 `1:1`；
         - **未命中任何已登记边（全面黄标探索连表）**：要求**两侧**均已按当前 `ON` 连接键（子集）在子查询/CTE 中预聚合到 `1:1`（静态判定标准：该侧源查询最外层含 `GROUP BY` 且分组键集 $\subseteq$ 该侧 `ON` 键集；或 `SELECT DISTINCT` 且投影键集 $\subseteq$ 该侧 `ON` 键集；或外层过滤了 `ROW_NUMBER() OVER (PARTITION BY <键集⊆ON键集> ...) = 1`）；通过后将整单标为 `lane = "yellow"` 并追加可读说明，未通过则拦截并提示先按连接键 CTE 预聚合；
  6. **最后一步：RLS 与逻辑视图纯净子查询包裹改写**：所有校验通过后，复制 AST，遍历每个非 CTE 的物理/逻辑 `exp.Table` 节点：
     - 若该表存在 `rls_dimension` 列，在 `rls_bypass=False` 时强制要求 `rls_filters` 提供非空列表（否则 Fail-Closed 拦截）；
     - 构造纯净安全内联子查询 `(SELECT <允许列列表> FROM <物理表或(已校验只读view_sql) AS _dp_v> [WHERE <裸列 IN (...)>]) AS <保留原别名或表短名>`；
     - 严禁在内层子查询注入 `DISTINCT`/`GROUP BY`/`LIMIT`/`UNION`，并确保外层原表限定符（如 `t.col` 或 `ads_daily.col`）与子查询别名完全一致，使 Doris Nereids 与 MySQL 8.0 `derived_merge` 保持零额外性能损耗。
- **为什么先校验、最后改写**：若先做 RLS 包裹再做分区裁剪和列血缘分析，新引入的内层子查询会让原表别名层级加深、干扰顶层 `WHERE` 识别与原列回溯；把改写放在全部校验通过后的最后一步，既逻辑最清晰，又能保证最终发往数仓的 SQL 100% 经过安全包裹。

### Decision 3: `EXPLAIN` 成本预检解析策略（10% 引擎专属）
- **Doris (`DorisAdapter.check_cost`)**：
  - 执行 `EXPLAIN <sql>`（复用只读会话配置与并发信号量，绝不真正扫描业务数据）；
  - 正则解析 `partitions=(\d+)/(\d+)` 获取各扫描节点命中分区数，超过 `config.max_partitions`（默认 `366`）即返回 `passed=False`；
  - 按节点块解析 `V?NESTED LOOP JOIN`：仅当节点内包含 `join op: CROSS JOIN`（或无 `eq join conjuncts` 且无 `other join predicates`）时，若非 `single_row_cross_join_safe=True` 且无法从计划子侧确认存在 `cardinality=1`（或 `limit: 1`），即判定为多行笛卡尔积拦截。
- **MySQL (`MySQLAdapter.check_cost`)**：
  - 执行 `EXPLAIN FORMAT=JSON <sql>` 并反序列化 JSON，递归遍历所有含 `"table"` 对象的字典节点（覆盖 `nested_loop`、`ordering_operation`、`grouping_operation`、`union_result`、`materialized_from_subquery` 等）；
  - 当节点的 `access_type == "ALL"` 且 `rows_examined_per_scan`（兼容回退 `rows_produced_per_join`）超过 `config.max_mysql_full_scan_rows`（默认 `100,000`）时返回 `passed=False`；小字典表扫描行数远低于门槛自动放行。

### Decision 4: 血缘传播式脱敏打码与双轨前厅确定性翻译器
- **血缘级 `masked` 传播（防别名/函数绕过脱敏）**：
  - 不仅对原样输出 `SELECT contact_phone` 打码，只要第 2 阶段提取的 `ColumnLineage.is_masked == True`（即该投影表达式引用了任意 `privacy == "masked"` 的物理列，哪怕写了 `AS tel` 或 `LOWER(contact_email)`），关口 3 一律在构造 `rows` 之前原地调用通用掩码函数覆盖该列所有非 `None` 值，保证明文零泄漏。
  - 通用形态掩码规则（无业务列名硬编码）：含 `@` 邮箱保留本地部分首字符与域名（`a***@domain.com`）；7 位及以上纯数字/电话保留前 3 后 4（`138****5678`）；长度 $\ge 4$ 普通串保留首尾各 1 字符中间 `****`；更短串统一打为 `***`。
- **双轨输出与 `unit` 格式化**：
  - `rows`: 脱敏后的原始 Python 值（`Decimal` / `int` / `float` / `date` / `str` / `None`），满足前端 ECharts 数值轴渲染与未来 DuckDB 二次计算；
  - `display_rows`: 与 `rows` 同键的展示字符串字典——若列挂了 `ValueAnchorAsset`（按 `(table_ref, column_name)` 建 `raw_value -> label` 映射，兼容数值/字符串匹配），优先翻译为中文标签（如 `2 -> "视频"`）；否则按 `unit` 格式化：
    - `ratio_0_1` → 乘 100 保留 2 位小数加 `%`（去除多余尾零，如 `0.256 -> "25.6%"`）；
    - `percent` / `pct` → 直接保留最多 2 位小数加 `%`；
    - `USD` → `"$1,234.57"`；`CNY` / `RMB` → `"¥1,234.57"`；
    - `count` / `integer` → 千分位整数 `"12,345"`；
    - 其他自定义单位 → 千分位最多 2 位小数（单位展示在 `ColumnDisplayMeta.display_name` 括号内，不报错）。
- **三层列说明书与松绑英文缩写**：
  1. 别名命中模块 `MetricAsset.code` → `source="metric"`, `lane="green"`, 中文名取 `metric.name`（带 `unit` 括号），格式化用 `metric.unit`；
  2. 投影为单物理列透传（即使起了别名如 `stat_date AS dt`）→ `source="column"`, `lane="green"`, 中文名取 `col.name`，挂载该列 `value_anchors` 与 `col.unit`；
  3. 其余衍生表达式 → `source="derived"`, `lane="yellow"`, 中文名直接采用 AI 输出列名（中文名或 `ROAS`/`CTR`/`CPI`/`LTV` 等英文缩写一律放行不拦截）。
- **水位线/回溯期与 0 行拼写建议**：
  - 依据第 2 阶段抽取的 `QueryDateRange` 与 `GuardrailContext.watermarks[table_ref]`、`table.lookback_days` 生成 `FreshnessNotice`；
  - `rows` 为空时，从原始 AST 的 `WHERE` 抽取 `col = 'literal'` / `col IN (...)` 字面量，对照该列已登记 `ValueAnchorAsset` 的 `raw_value`、`label`、`synonyms`，用 `difflib.get_close_matches(..., n=3, cutoff=0.45)` 生成 `EmptyResultSuggestion`。

## Risks / Trade-offs

- **[复杂 SQL 作用域与多表无前缀列歧义] → 缓解**：复杂嵌套子查询/CTE 中未限定表别名的同名列可能无法单靠 AST 精确判定归属；策略是**宁可显式报错要求 AI 补表别名（Fail-Closed）也不放任未定归属列绕过 PII/RLS 封锁**。
- **[非标准日期表达式导致静态跨度不可计算] → 缓解**：如 `stat_date >= (SELECT MAX(stat_date) FROM ...)` 虽是裸列过滤但无法静态算出天数；策略是在第 3 闸确认裸列过滤存在于顶层 `AND` 后放行，再交由第 5 闸 Doris `EXPLAIN` 的 `partitions=hit/total <= 366` 兜底拦截，并在无法静态解析日期区间时温和跳过水位线日期越界比对（不误报）。
- **[`EXPLAIN` 文本格式随 Doris 小版本微调] → 缓解**：使用宽松正则匹配 `partitions=(\d+)/(\d+)` 与 `V?NESTED LOOP JOIN`，并在单测里覆盖 Doris 2.x/3.x 真实 `EXPLAIN` 样本（已实测本地 Doris FE 输出）；对无法解析的计划文本保留 `raw_plan` 供排查。
- **[MySQL `EXPLAIN FORMAT=JSON` 不支持部分旧版方言或特异查询结构] → 缓解**：递归遍历整个 JSON 树提取所有 `"table"` 节点而非依赖固定嵌套路径，兼容单表、多表 `nested_loop`、`UNION` 与子查询物化节点。
- **[安全红区 (`risk:red`) 逻辑复杂易出边界漏洞] → 缓解**：单测须覆盖红队绕过用例（`OR 1=1`、CTE、`UNION ALL`、`LEFT JOIN` RLS 退化、PII 侧信道、`SELECT *`、`DATE_FORMAT` 分区失效、多对多裸连、嵌套掩码函数绕过、`guardrails/` 架构隔离边界），并在 `scripts/verify.py` 全绿后触发独立红区子 Agent 审查。

## Migration Plan

- 零数据库表变更、零 Alembic 迁移、零依赖变更；
- `AccessScope` 仅新增带默认值的可选字段，完全向后兼容所有既有测试与调用方；
- 回滚方式：直接回退代码提交即可，无持久化状态残留。

## Open Questions

- 无阻塞性未决问题（全部 8 项核心边界与默认阈值已在 `/opsx-explore /grill-me` 对齐并沉淀至 `docs/10-semantic-layer-design-draft-and-qa.md` Q44–Q47）。
