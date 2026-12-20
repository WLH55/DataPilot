# sql-ast-guardrails Specification

## Purpose

定义 90% 通用且引擎无关的 `sqlglot[c]` AST 四道前置安全护栏（只读与禁危险函数、视野门禁与列/PII 侧信道封锁及子查询包裹式 RLS 改写、顶层合取裸列分区裁剪、三态可加性与主键感知双事实表防扇出），以及版本/权限绑定的 SQL 缓存门禁，确保进入只读数仓前的每一条 SQL 均受确定性 AST 约束。

## Requirements

### Requirement: 引擎无关的语法解析、单语句只读防线与危险函数拦截
SQL 护栏 MUST 使用 `sqlglot` AST 按调用方传入的方言（如 `doris`、`mysql`、`duckdb`）解析 SQL，严禁仅依赖正则表达式做只读判断，且护栏实现代码 MUST NOT 出现按具体引擎名分支的特判逻辑或反向导入数仓适配器。系统 MUST 仅放行单条顶层只读查询（`SELECT`、带 `WITH` 的查询、或 `UNION`/`INTERSECT`/`EXCEPT` 集合查询）；任何语法错误 MUST 抛出 `RecoverableToolError`，而任何多语句拼接、写操作（`INSERT`/`UPDATE`/`DELETE`/`DROP`/`ALTER`/`TRUNCATE`/`CREATE`/`REPLACE`/`MERGE`/`GRANT`/`REVOKE`/`SET`/`LOAD`）、文件导出（`INTO OUTFILE`）或危险系统函数（如 `SLEEP`、`BENCHMARK`、`LOAD_FILE`、DuckDB 外部文件读取函数等）MUST 抛出 `FailClosedError`。

#### Scenario: 多语句分号注入或任意写操作被立即止损拦截
- **WHEN** 输入包含 `UPDATE ...` 或 `SELECT ...; DROP TABLE ...` 等写语句或分号拼接的多语句 SQL
- **THEN** 护栏基于 AST 解析结果立即抛出 `FailClosedError`，拒绝改写与执行

#### Scenario: 危险系统函数与文件读取函数被阻止
- **WHEN** 只读 `SELECT` 查询中调用 `SLEEP(10)`、`BENCHMARK(...)`、`LOAD_FILE(...)` 或未在受控上下文放行的外部文件读取函数
- **THEN** 护栏遍历 AST 函数节点后立即抛出 `FailClosedError`

#### Scenario: 语法损坏的 SQL 返回可重写错误而非安全熔断
- **WHEN** 模型生成括号未闭合或关键字拼错的非法 SQL
- **THEN** 护栏抛出 `RecoverableToolError` 并附带解析定位信息，供上层 Agent 在重试上限内局部修正

### Requirement: 视野门禁、联邦目录封锁与列/PII 侧信道全子句前置拦截
护栏 MUST 对 SQL 中引用的所有物理表（自动排除同查询内定义的 CTE 别名）执行以下前置检查：
1. 若表属于黑名单外部目录（如 `mysql_catalog.*`）或未出现在当前 `UserContext.table_grants` 中，MUST 立即抛出 `FailClosedError`；
2. 若表已授权但未出现在当前会话检索可见表集合（`visible_tables`，`Not-in-View`）中，MUST 抛出 `RecoverableToolError` 提示先检索表结构；
3. 对物理表直接使用 `SELECT *` 或 `SELECT alias.*` 时，MUST 抛出 `RecoverableToolError` 要求显式列出合法列名（从同查询 CTE/派生表执行 `SELECT *` 不受此阻断，因为底层物理表已通过安全子查询收口列范围）；
4. 任意未在 `TableGrant.allowed_columns` 中的禁查列，以及标注在 `TableGrant.pii_columns` 中的高敏明文列，只要出现在 `SELECT`、`WHERE`、`JOIN ON`、`GROUP BY`、`HAVING`、`ORDER BY`、`WINDOW` 或子查询任意位置，MUST 在执行前立即抛出 `FailClosedError` 防止排序/过滤侧信道反推。

#### Scenario: 设计师角色在 ORDER BY 中引用禁查成本列被前置封锁
- **WHEN** `designer` 角色的授权白名单仅包含 `material_id`、`material_name`、`clicks`、`impressions`、`stat_date`、`project_id`，且 SQL 虽未 `SELECT cost_micros` 但写入 `ORDER BY SUM(cost_micros) DESC`
- **THEN** 护栏在执行前检测到未授权列 `cost_micros` 并立即抛出 `FailClosedError`

#### Scenario: 高敏凭据或 PII 列在任意子句中被引用即被熔断
- **WHEN** 查询 `projects` 表时在 `SELECT` 或 `WHERE` 中引用被标记为 `pii_columns` 的密钥/高敏列（如 `ga_secret_file_name`、`ads_secret_file_name`）
- **THEN** 护栏在执行前立即抛出 `FailClosedError`

#### Scenario: 未经检索盲猜的已授权表触发 Not-in-View 可恢复打回
- **WHEN** 用户权限包含表 `fact_orders`，但本轮 `visible_tables` 中未包含该表
- **THEN** 护栏抛出 `RecoverableToolError`（错误码表明 `NOT_IN_VIEW`），引导先完成元数据检索

#### Scenario: 访问黑名单外部联邦目录被安全熔断
- **WHEN** SQL 引用 `mysql_catalog.prod_db.orders` 且 `mysql_catalog` 在 `forbidden_catalogs` 黑名单中
- **THEN** 护栏立即抛出 `FailClosedError` 阻断穿透在线库

### Requirement: 基于 AST 作用域遍历的子查询包裹式 RLS 改写
对通过表级与列级权限校验的每一处物理 `exp.Table` 引用（包括主查询、CTE 内部、`UNION ALL` 各分支、标量/关联子查询与 `LEFT JOIN` 右表），护栏 MUST 通过 `sqlglot.optimizer.scope.traverse_scope` 将物理表整节点替换为内联安全子查询 `(SELECT <allowed_non_pii_columns> FROM <table_fqn> WHERE <row_filters_and_chain>) AS <alias>`（无行过滤时仍保留列投影安全包裹或按显式允许列收口，且保留原表别名与 Doris `LATERAL VIEW` 等后置表函数依附关系）。护栏 MUST NOT 采用向原查询 `WHERE` 直接追加 `AND` 的方式注入行级权限。

#### Scenario: 带 OR 条件的越权试探无法穿透子查询包裹 RLS
- **WHEN** 操作员仅拥有 `project_id IN (9)` 行权限，输入 SQL 包含 `WHERE stat_date BETWEEN '2026-08-01' AND '2026-08-26' AND (project_id = 5 OR project_id = 9)`
- **THEN** 护栏将物理表改写为内联安全子查询 `(SELECT ... FROM google_ads_ad_group_country_daily WHERE project_id IN (9)) AS ...`，外层 `OR` 条件无法看到 `project_id = 5` 的任何行

#### Scenario: CTE、UNION ALL 与 LEFT JOIN 中的多处物理表引用全部独立包裹
- **WHEN** SQL 同时包含多个 CTE、`UNION ALL` 分支与 `LEFT JOIN` 且引用多张受 RLS 保护的物理表
- **THEN** 护栏仅包裹真实物理表而不误包裹 CTE 别名，且所有物理表引用均独立注入对应的 `RowFilter` 子查询，并保持改写后 SQL 在目标方言下语法合法可执行

#### Scenario: 带 Doris LATERAL VIEW EXPLODE 的物理表在 RLS 改写后保持合法语法
- **WHEN** Doris 查询对受 RLS 保护的表使用 `FROM mv_ads_material_performance LATERAL VIEW EXPLODE(tag_ids) t AS tag_id`
- **THEN** 护栏将物理表包裹为带别名的内联子查询，且保留 `LATERAL VIEW EXPLODE` 正常作用在该安全子查询输出上而不破坏语法

### Requirement: 顶层合取裸列分区裁剪与最大跨度门禁
当元数据声明某物理表配置了分区列（支持 `date` 字符串如 `'2026-11-01'` 与 `int_yyyymmdd` 整数如 `20260721`）时，护栏 MUST 校验该表所在的查询作用域的 `WHERE` 顶层 `AND` 合取链中存在针对该分区列的**裸列**有效范围谓词（`=`、`BETWEEN`、`IN`、或带上下界的 `>=`/`>` 与 `<=`/`<`），严禁分区列被套用函数（如 `DATE_FORMAT(stat_date, '%Y-%m') = '2026-11'`）或被包裹进 `OR` 分支，且查询区间跨度不得超过配置的最大允许天数（`max_span_days`）。违反上述任意条件时，护栏 MUST 抛出 `RecoverableToolError` 并明确提示合法裸列日期区间写法。

#### Scenario: WHERE 中对分区列套用 DATE_FORMAT 函数被拦截
- **WHEN** SQL 在 `WHERE` 中写入 `DATE_FORMAT(stat_date, '%Y-%m') = '2026-11'`
- **THEN** 护栏抛出 `RecoverableToolError`，提示禁止在分区列上包裹函数并要求改写为顶层 `AND` 裸列 `BETWEEN` 范围

#### Scenario: 分区条件混入 OR 分支或跨度超限被拦截
- **WHEN** SQL 写入 `WHERE stat_date = '2026-12-01' OR project_id = 5` 或日期区间超过表配置的 `max_span_days`
- **THEN** 护栏抛出 `RecoverableToolError` 阻断全分区扫描

#### Scenario: INT YYYYMMDD 与 DATE 两种裸列分区范围均正确放行
- **WHEN** 配置为 `int_yyyymmdd` 的表在顶层 `AND` 中使用 `first_session_date BETWEEN 20260721 AND 20260727`，或配置为 `date` 的表使用 `stat_date >= '2026-12-01' AND stat_date <= '2026-12-07'`，且跨度未超限
- **THEN** 分区裁剪闸通过放行

### Requirement: 三态可加性校验与主键感知双事实表防扇出
护栏 MUST 依据表元数据中的列三态可加性（`Additivity`）、必带过滤条件（`required_filters`）与表角色/复合主键（`table_role`、`primary_key`）执行语义安全校验：
1. 对 `Additivity.NON_ADDITIVE` 列直接调用 `AVG()` 或 `SUM()` 时，MUST 抛出 `RecoverableToolError`；
2. 对 `Additivity.SEMI_ADDITIVE` 列进行 `SUM()` 且未按该表时间/分区列分组保留单时点快照（即沿时间跨多天求和）时，MUST 抛出 `RecoverableToolError`；
3. 当表或认证指标声明了必带过滤条件但查询作用域未包含对应等值过滤时，MUST 抛出 `RecoverableToolError`；
4. 当单个 `SELECT` 作用域直接 `JOIN` 两张及以上 `fact` 角色物理表（未通过 CTE 或聚合子查询先预聚合其中一方）时，仅当 `JOIN ON` 等值连接键完整覆盖双方声明的复合 `primary_key`（1:1 粒度精确对齐）时允许放行，否则 MUST 判定为双事实表扇出风险（Chasm Trap）并抛出 `RecoverableToolError` 提示先按桥接键去重或分 CTE 预聚合。

#### Scenario: 对非可加比率列做 AVG 被拦截
- **WHEN** 查询对标注为 `non_additive` 的 `ctr` 列执行 `SELECT AVG(ctr) FROM ...`
- **THEN** 护栏抛出 `RecoverableToolError`，提示比率指标不可直接求平均而应分子分母分别求和后相除

#### Scenario: 半可加快照指标跨多天沿时间求和被拦截
- **WHEN** 查询对标注为 `semi_additive` 的期末活跃/在订列在多天日期区间内执行 `SUM(...)` 且未按日期列 `GROUP BY`
- **THEN** 护栏抛出 `RecoverableToolError` 阻断跨时点重复累加

#### Scenario: 双事实表粒度不一致直接 LEFT JOIN 被判定为 Chasm Trap 拦截
- **WHEN** 7 维主键的广告消耗事实表直接 `LEFT JOIN` 5 维主键的 GA4 新用户事实表且双方均未在 CTE 中预聚合或桥接去重
- **THEN** 护栏抛出 `RecoverableToolError`，提示存在扇出翻倍风险并建议分 CTE 预聚合或按公共粒度去重后关联

#### Scenario: 完整复合主键 1:1 对齐的双事实表关联被正确放行
- **WHEN** 两张事实表在 `JOIN ON` 中以等值条件完整匹配双方的全部复合主键列（如 7 键精确关联）
- **THEN** 防扇出闸判定为 1:1 无扇出关联并放行

### Requirement: 权限与语义版本绑定的 SQL 缓存门禁
系统提供 SQL 缓存键生成与读取校验能力时，缓存 Key MUST 确定性绑定规范化查询标识、`UserContext.rls_policy_hash` 与 `semantic_version`（仅缓存 SQL 文本，严禁缓存查询结果集），且任何缓存命中的 SQL 在执行前 MUST 重新完整通过最新护栏校验与 RLS 改写后方可放行。

#### Scenario: 权限哈希或语义版本变化导致旧 SQL 缓存自动失效
- **WHEN** 同一用户的 `rls_policy_hash` 或全局 `semantic_version` 发生变更
- **THEN** 计算得到的 SQL 缓存 Key 发生变化，不会命中变更前缓存的 SQL

#### Scenario: 缓存命中的 SQL 仍强制重过最新护栏
- **WHEN** 执行入口从 SQL 缓存命中一条历史 SQL 文本
- **THEN** 系统将其再次送入完整的 AST 护栏校验与 RLS 改写流程，若最新权限或规则已禁止该 SQL 则立即拦截
