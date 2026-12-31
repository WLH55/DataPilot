# sql-guardrails-and-translator Specification

## Purpose

Enforces engine-agnostic Gate 2 five-gate SQL AST hard guardrails (read-only/no-star, view whitelist/column blocklist/Fail-Closed RLS inline subquery wrapping/logical view expansion, top-level partition pruning and span limits, three-state additivity/metric route/yellow-lane 1:1 pre-aggregation join safety), pluggable Doris/MySQL EXPLAIN Gate 2.5 cost checks, Gate 3 lineage-propagated masking and dual-track deterministic Chinese front-of-house translation, and SafeQueryExecutor orchestration.

## Requirements

### Requirement: Incremental guardrail context and RLS access scope
系统 SHALL 在 `AccessScope` 中向后兼容地支持行权限范围 `rls_filters`（`rls_dimension -> 允许取值列表`）与显式管理员全权开关 `rls_bypass`（默认 `False`），并提供 `GuardrailContext` 用于从一次或多次 `RetrievalResult` 与 `TableExpandResult` 增量汇总本轮查询可见的语义上下文（视野白名单、物理表/逻辑视图定义、列元信息、已登记 Join 边、指标定义、编码字典 `value_anchors`、表级水位线日期与列级漂移阻断列表 `blocked_assets`）。

#### Scenario: 翻书展开新表后白名单增量合并
- **WHEN** 首轮 `retrieve_context` 召回表 `A`，随后调用 `expand_table` 展开表 `B`，并将两次结果依次合入同一个 `GuardrailContext`
- **THEN** `GuardrailContext` 同时包含表 `A` 与表 `B` 的允许列、脱敏列、水位线、编码字典与已登记关联边，且不丢失原有权限约束与漂移阻断清单

#### Scenario: 保持已有 AccessScope 调用方兼容
- **WHEN** 调用方仅传入原有参数构造 `AccessScope(allowed_table_refs=..., can_view_masked=True)`
- **THEN** `rls_filters` 默认为空映射、`rls_bypass` 默认为 `False`，现有检索行为不受影响

### Requirement: Gate 2.1 — Read-only SQL syntax and star-projection prohibition
系统 SHALL 使用 `sqlglot` 按目标方言解析待执行 SQL，仅放行单条只读 `SELECT` 或 `UNION` 查询；系统 MUST 拦截空 SQL、语法错误、多语句拼接、任意 DDL/DML、可执行注释、优化器 Hint、危险系统函数、表值函数、未授权外部 Catalog、任意 `SELECT *`/`alias.*`（保留 `COUNT(*)`），以及零业务表或零业务列读取的纯常量/`SELECT NULL` 伪造查询（外层投影至少引用一个真实物理列或 `COUNT(*)`）。

#### Scenario: 拦截写操作、多语句与危险函数
- **WHEN** 输入包含 `DELETE FROM ...`、`SELECT 1; DROP TABLE ...`、可执行注释 `/*!50000 ...*/` 或 `SELECT SLEEP(10)`
- **THEN** 护栏拒绝放行，返回 `passed = False` 及对应违规代码与可读错误说明

#### Scenario: 禁止 SELECT * 但放行 COUNT(*)
- **WHEN** 分别提交 `SELECT * FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'`、`SELECT a.* FROM tianji_bi.ads_daily a WHERE a.stat_date = '2026-12-26'` 与 `SELECT COUNT(*) AS cnt FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'`
- **THEN** 前两条因包含通配列投影被拦截并提示显式写出列名，第三条 `COUNT(*)` 正常通过第 1 闸

#### Scenario: 拦截零业务列读取的 SELECT NULL 或纯常量伪造查询
- **WHEN** 提交 `SELECT NULL AS total_cost`、`SELECT 9999999 AS profit` 或 `SELECT 0 AS total_cost FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26' LIMIT 1`
- **THEN** 护栏直接拦截并提示数仓查询必须真实读取业务表物理列或 `COUNT(*)`，防止伪造合法数据对象

### Requirement: Gate 2.2 — View whitelist, column blocklist, logical view expansion, and Fail-Closed RLS wrapping
系统 SHALL 强制所有查询引用的物理表或逻辑视图均存在于当前 `GuardrailContext` 视野白名单内且未被漂移阻断（`Not-in-View`）；严禁 `pii` 列、未授权 `confidential` 列、未授权 `masked` 列、漂移阻断列以及未在允许列清单内的列出现在 `SELECT`/`WHERE`/`GROUP BY`/`HAVING`/`ORDER BY`/`ON`/子查询等任意位置。对配置了 `rls_dimension` 列的表，系统 MUST 严格执行 **Fail-Closed**：当 `rls_bypass=False` 且 `rls_filters` 中缺失该维度或对应取值列表为空时直接拦截报错；授权有效时，系统 MUST 将 AST 中每一处物理表或逻辑视图（`view_sql`）整节点替换为纯净安全内联子查询 `(SELECT <允许列> FROM <原表或(view_sql)> WHERE <裸列RLS条件>) AS <alias>`，从根源上免疫 `OR 1=1`、CTE、`UNION ALL` 与 `LEFT JOIN` 行权限绕过。

#### Scenario: 拦截视野外盲猜表与漂移阻断表/列
- **WHEN** SQL 引用未在本轮视野白名单中的表，或引用 `blocked_assets` 中标记为不兼容漂移的列
- **THEN** 护栏直接拦截并说明对应表不在当前视野或该列已因底层结构漂移暂停服务

#### Scenario: 全子句封锁 PII 与未授权机密列防侧信道枚举
- **WHEN** SQL 虽未在 `SELECT` 中输出 `pii` 列 `phone_plain`，但在 `WHERE phone_plain LIKE '138%'`、`GROUP BY phone_plain`、`HAVING` 或 `ORDER BY phone_plain` 中引用了它
- **THEN** 护栏在执行前即拦截该 SQL，绝不发往数仓

#### Scenario: RLS 缺失授权时严格 Fail-Closed
- **WHEN** 表 `ads_daily` 的 `country_code` 列标注了 `rls_dimension = "country"`，而调用方 `AccessScope(rls_bypass=False, rls_filters={})` 或 `rls_filters={"country": ()}`
- **THEN** 护栏直接拒绝放行并提示缺少行权限维度 `country` 的有效授权

#### Scenario: RLS 纯净子查询包裹免疫 OR 1=1、CTE、UNION ALL 与 LEFT JOIN 绕过
- **WHEN** `AccessScope(rls_filters={"country": ("US", "CA")})` 查询带 `OR 1=1`、CTE 复用、`UNION ALL` 或 `LEFT JOIN` 的 SQL
- **THEN** 改写后 SQL 将每一处受控物理表独立包裹为 `(SELECT <允许列> FROM db.tbl WHERE country_code IN ('US', 'CA')) AS <alias>`，外层 `OR 1=1` 无法越权读取 `US`/`CA` 以外数据，且右表 RLS 不会下推到外层 `WHERE` 导致 `LEFT JOIN` 退化为 `INNER JOIN`

#### Scenario: 逻辑视图 view_sql 自动展开并叠加列裁剪与 RLS
- **WHEN** SQL 查询登记了 `view_sql` 的逻辑视图表名且用户具备合法行权限
- **THEN** 护栏校验 `view_sql` 为只读查询后，将逻辑表名替换为 `(SELECT <允许列> FROM (<view_sql>) AS _dp_v WHERE <裸列RLS条件>) AS <alias>`

### Requirement: Gate 2.3 — Top-level bare-column partition pruning and date span guard
对配置了 `partition_column` 的表，系统 SHALL 强制对应查询作用域的顶层 `AND` 合取过滤链中存在对该分区列的裸列过滤条件（支持 `=`、`IN`、`BETWEEN`、`>=`/`>` 与 `<=`/`<`、及右侧标准相对日期函数如 `CURRENT_DATE() - INTERVAL N DAY` / `DATE_SUB(...)`）；系统 MUST 拦截缺失分区过滤、对分区列套用函数或运算（如 `DATE_FORMAT(stat_date, ...)`、`YEAR(stat_date)`）、将分区条件放入 `OR` 分支以及仅写上界不写下界（如 `stat_date <= '2026-12-26'`）的写法。系统 MUST 校验静态可算查询跨度不超过 `max_partition_span_days`（默认 `366` 天，可配置）；当仅写下界未写上界（如 `stat_date >= '2026-12-01'`）时，MUST 按该表 `timezone` 的当前日期计算跨度并在超限时拦截。未配置 `partition_column` 的表（如字典表）不强制分区过滤。

#### Scenario: 拦截缺失分区过滤、套函数与 OR 穿透
- **WHEN** 对配置 `partition_column = "stat_date"` 的表提交缺失 `stat_date` 条件、写 `DATE_FORMAT(stat_date, '%Y-%m') = '2026-12'` 或写 `stat_date = '2026-12-26' OR country_code = 'US'` 的 SQL
- **THEN** 护栏拒绝放行并明确指出须在顶层 `AND` 中使用裸列 `stat_date` 过滤

#### Scenario: 校验默认 366 天最大跨度与单边下界
- **WHEN** 在表时区当前日期为 `2026-12-27` 时，分别提交 `stat_date >= '2026-01-01' AND stat_date <= '2026-12-27'`（361 天）、`stat_date >= '2026-12-01'`（27 天）、`stat_date >= '2025-01-01'`（726 天）与 `stat_date <= '2026-12-26'`（无下界）
- **THEN** 前两条通过第 3 闸，后两条因跨度超 366 天或缺失下界被拦截

#### Scenario: 未配置分区列的字典表免检分区条件
- **WHEN** 单独查询未配置 `partition_column` 的字典表 `projects`
- **THEN** 不因缺少日期条件触发第 3 闸拦截

### Requirement: Gate 2.4 — Three-state additivity, metric route enforcement, and fan-out / yellow-lane pre-aggregation guard
系统 SHALL 在 AST 层面执行口径防呆与防翻倍检查：
- **三态可加性**：拦截对 `additivity == "non_additive"` 的列或指标外层使用 `AVG()` / `SUM()`；拦截对 `additivity == "semi_additive"` 的列或指标在未限定单一分区日期且未按分区日期列分组时的跨日期 `SUM()`；
- **单表指标路线 `routes[]`**：若投影列使用已登记单表指标的 `code` 作为别名（如 `AS ad_spend`），其所依赖基表 MUST 属于该指标 `routes[]` 之一，且单条 SQL 不得将同一指标的多条路线表混在一起重复聚合；
- **连表防翻倍与全面允许黄标探索**：
  - 匹配已登记安全边（`one_to_one` 或按有向 `left -> right` 对齐的 `many_to_one`，且满足登记 `ON` 连接键与 `extra_condition`）时直接放行，保持绿标；
  - 匹配已登记 `many_to_many` / `one_to_many` 边，或连接两张均在视野白名单内但未登记 `JoinAsset` 的表（全面允许探索，不设高风险表硬锁）时，护栏 MUST 通过纯 AST 静态检查确认多行侧（未登记边要求两侧）已先在子查询或 CTE 中按当前 `JOIN` 连接键（或其子集）执行 `GROUP BY` / `SELECT DISTINCT`（或按连接键分区 `ROW_NUMBER() = 1` 去重）预聚合到 `1:1`；满足预聚合的未登记边放行并将本次决策标为 `lane = "yellow"` 且记录清晰说明，未预聚合则直接拦截并提示改写方法。

#### Scenario: 拦截非可加比率误用 AVG 与半可加指标跨天 SUM
- **WHEN** 对 `additivity = "non_additive"` 的 `roas` 列执行 `AVG(roas)`，或对 `additivity = "semi_additive"` 的 `dau` 列在多天区间不按天分组直接执行 `SUM(dau)`
- **THEN** 护栏拒绝放行并分别提示不可对比率列直接求均值与半可加指标不可跨时间累加

#### Scenario: 校验单表指标路线 routes[] 归属
- **WHEN** 单表指标 `ad_spend` 仅配置路线表 `ads_daily` 与 `ads_hourly`，SQL 却从 `mv_material` 产出 `AS ad_spend`，或把 `ads_daily` 与 `ads_hourly` 混连产出 `AS ad_spend`
- **THEN** 护栏拦截并提示所选表不属于该指标认证路线或不得混用多条路线

#### Scenario: 已登记安全边直连走绿标，未登记探索边要求两侧 1:1 预聚合走黄标
- **WHEN** 分别提交：（1）按已登记 `many_to_one` 边 `ads_daily LEFT JOIN country_info ON ...`；（2）两张在视野内但未登记边的表直接裸连 `ads_daily JOIN ga4_users ON ...`；（3）两张未登记边的表先在各自 CTE 中 `GROUP BY stat_date, country_code` 预聚合到 `1:1` 再连
- **THEN** （1）通过且 `lane = "green"`；（2）因未预聚合存在翻倍风险被拦截；（3）通过且 `lane = "yellow"` 并附未登记探索连表的预聚合说明

### Requirement: Gate 2.5 — Engine-agnostic guardrail boundary and pluggable adapter EXPLAIN cost check
`src/datapilot/data/guardrails/` MUST 严格保持引擎无关（严禁导入 `datapilot.data.adapters` 或出现 `doris`/`mysql` 引擎分支）。10% 引擎专属物理成本预检 MUST 封装在 `WarehouseAdapter.check_cost()` 中：
- `DorisAdapter.check_cost()` SHALL 执行 `EXPLAIN <sql>`，解析所有 `VOlapScanNode` 的 `partitions=hit/total`，当任意表命中分区数超过 `max_partitions`（默认 `366`，可配置）时拦截；当执行计划出现无连接条件（无等值条件且无其他连接谓词）的 `VNESTED LOOP JOIN` / `NESTED LOOP JOIN`（`CROSS JOIN`）时拦截多行笛卡尔积，但放行一侧明显为单行（如全表汇总无 `GROUP BY` / `LIMIT 1` 或计划单侧 `cardinality <= 1`）的占比组合；
- `MySQLAdapter.check_cost()` SHALL 执行 `EXPLAIN FORMAT=JSON <sql>`，递归解析执行计划中所有表访问节点，当出现 `access_type == "ALL"` 且预估扫描行数超过 `max_mysql_full_scan_rows`（默认 `100,000`，可配置）时拦截，放行小字典表扫描。

#### Scenario: Doris EXPLAIN 拦截超限分区与多行笛卡尔积并放行单行占比 CROSS JOIN
- **WHEN** `DorisAdapter.check_cost()` 分别解析：（1）`partitions=500/730`；（2）两张多行表无条件 `VNESTED LOOP JOIN (CROSS JOIN)`；（3）多行表与单行汇总 CTE（`cardinality=1`）的 `CROSS JOIN`
- **THEN** （1）与（2）返回 `passed = False` 并附明确成本拦截原因，（3）返回 `passed = True`

#### Scenario: MySQL EXPLAIN JSON 拦截大表全表扫并放行小字典表
- **WHEN** `MySQLAdapter.check_cost()` 分别解析：（1）`access_type="ALL"` 且 `rows_examined_per_scan=500000`；（2）小字典表 `access_type="ALL"` 且 `rows_examined_per_scan=200`
- **THEN** （1）返回 `passed = False` 拦截大表全表扫描，（2）返回 `passed = True` 放行小字典表

#### Scenario: guardrails 包严格满足架构隔离红线
- **WHEN** 运行 `tests/unit/test_architecture_boundaries.py`
- **THEN** `src/datapilot/data/guardrails/` 零违规通过全部导入白名单与引擎分支检查

### Requirement: Gate 3 — Post-execution masking, deterministic Chinese front-of-house translator, freshness notices, and empty-result suggestions
系统 SHALL 对数仓返回结果执行后置处理并输出 `GuardedQueryResult`：所有血缘涉 `masked` 列原地打码，严禁在 `rows`、`display_rows` 或落盘数据中出现明文；按三层顺序产出 `ColumnDisplayMeta` 及四层确定性 `additivity`；懒格式化前 N 行 `display_rows` 预览（默认 40 行）；生成水位线/回溯期提醒；当结果为空行或**无 `GROUP BY` 的纯聚合全空（单行全 `NULL`/`COUNT=0`）**时，基于离线 `ValueAnchorAsset` 输出 `difflib` 建议，且保持 `status="ok"` 不强制重试。

#### Scenario: masked 列即使重命名或包裹函数也绝不泄露明文
- **WHEN** SQL 查询 `contact_phone AS tel` 与 `LOWER(contact_email) AS email_l`，底层原始值为 `"13812345678"` 与 `"Alice@Example.com"`
- **THEN** `rows` 与 `display_rows` 中对应值均已被掩码为 `"138****5678"` 与 `"a***@example.com"`，结果对象任何位置均不出现原始明文

#### Scenario: 双轨输出三层翻译并松绑英文缩写
- **WHEN** 查询返回官方指标 `ad_spend`（`unit="USD"`, 值 `1234.5678`）、`ctr`（`unit="ratio_0_1"`, 值 `0.0256`）、别名化物理列 `asset_type AS tp`（值 `2`，编码 `2=视频`）及探索衍生列 `SUM(cost)/SUM(clicks) AS CPC`（值 `0.45`）
- **THEN** `rows` 保留精确原始值 `1234.5678` / `0.0256` / `2` / `0.45`；`display_rows` 输出 `"$1,234.57"` / `"2.56%"` / `"视频"` / `"0.45"`；`columns` 将前三列标为 `green`、将 `CPC` 标为 `yellow` 且放行不拦截，整单 `lane = "yellow"`

#### Scenario: ColumnDisplayMeta 按四层确定性链条填充 additivity
- **WHEN** SQL 投影同时包含：（1）官方指标 `roi_6`（`additivity="non_additive"`）；（2）原表物理列 `dau`（`additivity="semi_additive"`）；（3）临时除法衍生列 `SUM(clicks) * 100.0 / NULLIF(SUM(impressions), 0) AS custom_ctr`；（4）纯聚合衍生列 `COUNT(*) AS row_cnt`；（5）复杂窗口表达式 `LAG(cost) OVER (ORDER BY stat_date) AS prev_cost`
- **THEN** 对应 `ColumnDisplayMeta.additivity` 依次为 `"non_additive"`、`"semi_additive"`、`"non_additive"`、`"additive"` 与 `None`

#### Scenario: 查询超水位线或落入回溯期生成提醒角标
- **WHEN** 表 `ads_daily` 的 `watermark_date = "2026-12-26"`、`lookback_days = 7`，查询条件为 `stat_date BETWEEN '2026-12-24' AND '2026-12-27'`
- **THEN** `freshness_notices` 同时包含“晚于最新完整数据日期 `2026-12-26`”与“落入 `7` 天回溯稳定期”两条结构化提醒

#### Scenario: 0 行结果触发 difflib 编码词典拼写建议
- **WHEN** 查询条件写 `WHERE country_code = 'USA'` 且返回 0 行，`country_code` 已登记编码 `raw_value='US', label='美国', synonyms=['美区']`
- **THEN** `empty_result_suggestions` 提示相近已登记编码 `'US'`（美国）

#### Scenario: 纯聚合单行全 NULL 结果触发离线编码词典拼写建议
- **WHEN** 查询条件写 `WHERE country_code = 'USA'` 并执行 `SELECT SUM(cost) AS total_cost FROM ...`（无 `GROUP BY`，返回 1 行 `[{"total_cost": None}]`），且 `country_code` 已登记 `'US'`（美国）
- **THEN** 返回 `status = "ok"` 且 `empty_result_suggestions` 提示相近已登记编码 `'US'`（美国），不强制扣重试次数

### Requirement: End-to-end SafeQueryExecutor orchestration and schema-drift signaling
系统 SHALL 在 `SafeQueryExecutor` 中编排「关口 2 AST → `adapter.check_cost()` → 只读拉数 → 关口 3 脱敏与翻译」。单次拉数上限默认可配至 `10,000` 行（`DATAPILOT_MAX_QUERY_ROWS`）：若顶层 SQL 无 `LIMIT` 或 `LIMIT > max_rows`，AST 自动改写为 `LIMIT max_rows + 1` 试探并在拿到第 `max_rows + 1` 行时丢弃该行并置 `is_truncated = True`（`status="ok"`）；若原 SQL 写了 `LIMIT <= max_rows`，原样保留且 `is_truncated = False`。同时，传给 `adapter.check_cost()` 的 `cost_check_sql` MUST 在注入人造 `LIMIT max_rows + 1` 之前生成，且对无顶层 `GROUP BY`、含顶层非窗口/非子查询聚合函数的单条纯聚合 `SELECT` 查询，MUST 在 `cost_check_sql` 与 `rewritten_sql` 两边均跳过多余的人造 `LIMIT max_rows + 1`。护栏拦截时零查库；遇结构漂移报错置 `schema_drift_suspected = True`。

#### Scenario: 护栏拦截时零数仓调用
- **WHEN** 向 `SafeQueryExecutor.execute()` 提交违反只读、权限、分区或防翻倍规则的 SQL
- **THEN** 不触发 `adapter.check_cost()` 与 `adapter.fetch_rows()`，直接返回 `status = "blocked"` 与精确拦截原因列表

#### Scenario: 实库撞到 Unknown column 时标注结构漂移信号
- **WHEN** 护栏通过但实库执行抛出 MySQL/Doris 错误码 `1054`（Unknown column）
- **THEN** 返回 `status = "execution_error"`、`schema_drift_suspected = True` 与本次引用的 `table_refs`，且不崩溃吞异常

#### Scenario: 超上限结果通过 LIMIT max_rows+1 精准标记截断而小 LIMIT 保持完整
- **WHEN** 配置 `max_rows = 100`，分别执行（1）无 `LIMIT` 且实际匹配 150 行的 SQL；（2）显式带 `LIMIT 20` 且实际匹配 150 行的 SQL
- **THEN** （1）在数据库侧按 `LIMIT 101` 执行，最终返回 100 行且 `is_truncated = True`、`status = "ok"`；（2）按原 `LIMIT 20` 执行，返回 20 行且 `is_truncated = False`

#### Scenario: EXPLAIN 成本预检隔离人造 LIMIT+1 且无 GROUP BY 纯聚合跳过多余 LIMIT+1
- **WHEN** 配置 `max_rows = 100`，分别执行（1）无 `LIMIT` 的普通明细查询；（2）无 `GROUP BY` 的纯聚合查询 `SELECT SUM(cost_micros) AS total_cost FROM tianji_bi.ads_daily WHERE stat_date = '2026-12-26'`
- **THEN** （1）`adapter.check_cost()` 收到不含人造 `LIMIT 101` 的 `cost_check_sql`，`adapter.fetch_rows()` 收到带 `LIMIT 101` 的 `rewritten_sql`；（2）`adapter.check_cost()` 与 `adapter.fetch_rows()` 均不附加多余的 `LIMIT 101`，避免触发数据库 `LIMIT` 优化器误选低效索引

### Requirement: Deterministic column value_type and semantic_role derivation
`ResultTranslator` 与 `DuckDbExecutor` MUST 复用同一套确定性推断逻辑填充 `ColumnDisplayMeta.value_type`（`temporal` / `numeric` / `categorical` / `boolean`）与 `semantic_role`（`temporal` / `dimension` / `measure` / `id`）：优先读取来自 Layer 1 `ColumnAsset.data_type` 的物理 SQL 类型并结合语义线索（分区列、`additivity`、官方指标、`has_value_anchors`、`rls_dimension`、`*_id` 命名）；仅当读取旧发布包缺失物理类型或面对衍生表达式时，再按 AST / Python 运行时值类型兜底推断。

#### Scenario: Zero-row query still derives accurate value_type and semantic_role from physical data_type
- **WHEN** SQL 查询 `stat_date`（`DATE` 分区列）、`project_id`（`BIGINT` RLS 列）与 `cost`（`DECIMAL` 可加指标）返回 0 行结果
- **THEN** `ColumnDisplayMeta` 仍准确标注 `stat_date` 为 `("temporal", "temporal")`、`project_id` 为 `("numeric", "id")`、`cost` 为 `("numeric", "measure")`

#### Scenario: Encoded integer column and DuckDB derived ratio derive non-misleading roles
- **WHEN** 查询返回带值锚点的整数列 `slot`（`INT`, `has_value_anchors=True`），或 DuckDB 计算衍生列 `b.rev / NULLIF(a.cost, 0) AS custom_roi`
- **THEN** `slot` 标注为 `semantic_role="dimension"`（防误作 Y 轴度量），`custom_roi` 标注为 `value_type="numeric"`、`semantic_role="measure"`、`additivity="non_additive"`

### Requirement: Canonical international standard unit formatting across backend, frontend, and semantic packs
前后端数据格式化器与出厂语义资产包 MUST 统一采用英文国际标准单位码，严禁在代码中硬编码中文单位别名分支：ISO 4217 货币码（`USD` 输出 `$`、`CNY` 输出 `¥` 等）、`%`/`percent`/`pct` 直接拼 `%`（不再 ×100）、`ratio_0_1` 先 ×100 再拼 `%`、`count`/`integer`/`int` 输出千分位整数，其余自定义单位原样挂于表头或坐标轴标题括号。投放测试语义包 `evals/semantic_packs/investment_analysis.yaml` MUST 同步清洗为国际标准单位码。

#### Scenario: Backend translator and frontend formatter produce identical display for standard units
- **WHEN** 分别使用后端 `format_cell_display` 与前端 `formatValue` 格式化 `USD=12345.67`、`CNY=88.5`、`%=44.68`、`ratio_0_1=0.4468`、`count=8900`
- **THEN** 两端一致输出 `"$12,345.67"`、`"¥88.50"`、`"44.68%"`、`"44.68%"` 与 `"8,900"`（不把 `%` 二次乘 100）

#### Scenario: Investment analysis semantic pack uses canonical international unit codes
- **WHEN** 校验 `evals/semantic_packs/investment_analysis.yaml` 中所有列与指标的 `unit` 字段
- **THEN** 不再出现中文货币或计数单位（如 `美元`、`次`、`人`），全部规范为国际标准码（如 `USD`、`%`、`count`）
