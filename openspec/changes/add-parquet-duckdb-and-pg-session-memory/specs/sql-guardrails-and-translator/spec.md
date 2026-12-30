# Spec Delta

## MODIFIED Requirements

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
