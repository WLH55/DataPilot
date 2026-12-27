# Design

## Context

- 动机与范围见 [proposal.md](./proposal.md)；行为契约见 `specs/warehouse-probes-and-drift/spec.md` 与 `specs/semantic-governance-tools/spec.md`。
- 现状：Spec 1 与 Spec 2-A 已归档并上线；`src/datapilot/data/adapters/` 已落地 `DorisAdapter` / `MySQLAdapter`；`src/datapilot/semantic/warehouse_store.py` 已拆为独立 `WarehouseSyncStore`；`src/datapilot/semantic/store.py` 专职管理语义资产与发布快照。
- 风险分类与架构红线：
  - `src/datapilot/db/` 与 `src/datapilot/data/adapters/` 属 `.github/risk-rules.json` 的 `risk:red` 路径；代码实现并通过本地验证后须拉起独立子 Agent 专审红区与边界；
  - `data/adapters/` 保持单向依赖，严禁反向导入 `datapilot.semantic`；
  - 全局禁用 `asyncpg`、`sqlalchemy.orm`、`langchain`；不新增任何第三方依赖。

## Goals / Non-Goals

**Goals:**
- 将 Join 唯一性判定、改动指标筛选与冒烟 SQL 组装、物理类型兼容性矩阵以及针对 `ReleasePackage` 的列级漂移追溯全部实现为无数据库/无网络依赖的纯函数（`src/datapilot/semantic/probes.py`），离线单测毫秒级全覆盖。
- 仅新增 1 张无外键表 `semantic_drift_issues`（Alembic `0003`），Join 测通与冒烟预览均实时返回结果不建冗余历史表。
- 三合一改表漂移监测（定时巡检 / 手动同步联动 / 在线 `1054`/`1146` 报错即时复核）共享同一套纯函数判定与入库/自动消解逻辑，绝不篡改只读历史快照，绝不株连同表健康指标。

**Non-Goals:**
- 在 `publish()` 事务内强绑数仓实库冒烟网络调用（冒烟预览保持独立入口）。
- 在线 SQL 执行前 AST 五道护栏消费 `semantic_drift_issues` 做查询拦截（归 Spec 4）。
- 治理后台 REST API 与前端向导界面（归 Spec 5）。

## Decisions

### D1 模块布局与依赖方向

| 路径 | 风险分级 | 职责 |
| :--- | :---: | :--- |
| `src/datapilot/db/tables.py` + `migrations/versions/rev_0003_semantic_drift_issues.py` | `risk:red` | 新增无外键表 `semantic_drift_issues` 与局部唯一索引 `uq_semantic_drift_issues_active` |
| `src/datapilot/data/adapters/base.py` / `doris.py` / `mysql.py` | `risk:red` | 扩展受控只读 `fetch_rows(sql, params, max_rows=...)`（强制经 `validate_readonly_view_sql` 校验与去注释重构）与轻量批量 `fetch_table_column_signatures`（单条 `INFORMATION_SCHEMA.COLUMNS` 查询，不扫业务表行） |
| `src/datapilot/semantic/probes.py` | 常规 | 纯函数：Join 探针 SQL 组装与基数校验、改动指标筛选与 1 天冒烟 SQL 组装、类型兼容性矩阵 `is_type_change_breaking`、基于 `ReleasePackage` 的列级 AST 漂移受影响资产追溯 `find_drifted_release_assets` 与错误码判定 `is_schema_drift_db_error` |
| `src/datapilot/semantic/warehouse_store.py` | 常规 | `WarehouseSyncStore` 新增 `probe_join`、`smoke_preview_domain`、`patrol_schema_drift`、`recheck_table_on_error`、`list_drift_issues` 及同步后联动漂移刷新 |
| `src/datapilot/semantic/store.py` | 常规 | 在 `publish()` 与 `rollback()` 切完 `semantic_active_releases` 的同一事务内调用轻量漂移对账 helper，自动消解不再依赖漂移列的旧告警（回滚至含死列旧版时同步恢复标红） |
| `src/datapilot/semantic/cli.py` | 常规 | 新增 `probe-join`、`smoke`、`drift-check`、`drift-list` 子命令 |

依赖方向保持严格无环：`core/` ← `data/adapters/` ← `semantic/linter.py`, `semantic/probes.py`, `semantic/sync.py` ← `semantic/store.py` ← `semantic/warehouse_store.py` ← `semantic/cli.py`。

### D2 PostgreSQL 表结构 `semantic_drift_issues`（Alembic `0003`）

```text
semantic_drift_issues (无外键)
├── id            BIGINT IDENTITY PRIMARY KEY
├── domain_code   TEXT NULL                 -- 受影响模块代号（全局边/表自身为 NULL）
├── asset_type    TEXT NOT NULL             -- 'table'|'join'|'metric'|'value_anchor'|'verified_query'
├── asset_key     TEXT NOT NULL             -- 受影响资产唯一身份证
├── table_ref     TEXT NOT NULL             -- 发生结构变更的物理表
├── column_name   TEXT NULL                 -- 变更物理列名（整表缺失时为 NULL）
├── drift_kind    TEXT NOT NULL             -- CHECK IN ('table_missing','column_dropped','column_type_changed')
├── status        TEXT NOT NULL DEFAULT 'incompatible'  -- CHECK IN ('incompatible','resolved')
├── detail        TEXT NOT NULL             -- 给管理员和用户看的大白话原因
├── detected_at   TIMESTAMPTZ NOT NULL DEFAULT now()
└── resolved_at   TIMESTAMPTZ NULL
```

- 局部唯一索引 `uq_semantic_drift_issues_active`：`(asset_type, asset_key, table_ref, COALESCE(column_name, '')) WHERE status = 'incompatible'`，保证重复定时巡检对同一未消解故障仅原地保留 1 条记录，同时保留历史已 `resolved` 记录可审计追溯。
- 普通组合索引 `ix_semantic_drift_issues_domain_status`：`(domain_code, status)`，支撑 Spec 4 在线问数毫秒级读取某模块当前全部阻断资产。
- 同步更新 `tests/conftest.py` 的 `TRUNCATE` 语句覆盖 `semantic_drift_issues`。

### D3 `WarehouseAdapter` 受控只读查询与轻量批量巡检

- **`fetch_rows(sql, params=None, *, max_rows=20, database=None, catalog=None)`**：
  - 复用 `validate_readonly_view_sql(sql, forbid_external_catalog=(self.engine_type == "doris"), dialect=self.engine_type)`，先拦截 `/*!` 可执行注释、`/*+` Hint、DDL/DML、危险函数与 Doris 外部联邦库，再输出去注释重构 SQL 并在现有信号量、会话超时/内存/只读约束下执行；
  - 用 `cursor.fetchmany(max_rows)` 硬截断返回行数，防止意外拉回大结果集。
- **`fetch_table_column_signatures(database, table_names)`**：
  - 仅执行 1 条参数化 `SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, COLUMN_TYPE FROM information_schema.columns WHERE TABLE_SCHEMA = %s AND TABLE_NAME IN (...) ORDER BY TABLE_NAME, ORDINAL_POSITION`，不扫业务表任何一行数据、也不批量执行 `SHOW CREATE TABLE`；
  - 巡检策略采用**两段式提速**：先用批量 `INFORMATION_SCHEMA.COLUMNS` 结果对比 `warehouse_table_states`；仅当表消失或某表归一化列集合出现差异时，才对该单表执行 `inspect_tables(tables=[t_name])` 拉取精确类型（如 Doris `SHOW CREATE TABLE` 里的 `BITMAP`/`HLL`），彻底兼顾毫秒级巡检与零误报。

### D4 Join 探针、冒烟预览与类型兼容性纯函数细节（`probes.py`）

- **Join 探针 SQL 组装**：
  - 所有库名、表名、列名严格走 `quote_backtick`；`extra_condition` 先经 `parse_safe_expression` 校验安全；
  - 普通右表（及 `one_to_one` 时的左表）唯一性查询：
    - 1 条聚合查询：`SELECT COUNT(*) AS total_rows, SUM(CASE WHEN <any_key_null> THEN 1 ELSE 0 END) AS null_key_rows, COUNT(DISTINCT <non_null_key_tuple>) AS distinct_keys FROM db.tbl`（多列键使用 `CONCAT_WS('\x1f', CAST(k1 AS CHAR), ...)` 配合 `WHERE k1 IS NOT NULL AND k2 IS NOT NULL` 兼容 Doris 与 MySQL 双方言！）；
    - 若存在重复键，再跑 1 条 `SELECT k1, ..., COUNT(*) AS dup_cnt FROM db.tbl WHERE ... GROUP BY k1, ... HAVING COUNT(*) > 1 ORDER BY dup_cnt DESC LIMIT 5` 拿最多 5 个样例；
  - 同源且带跨表 `extra_condition`（如 `l.stat_date BETWEEN r.start_date AND r.end_date`）时：
    - 要求左表 `table_ref` 与右表同数据源；若左表配了 `partition_column`，取左表最新 1 天分区值（优先 `watermark_date`，缺失时即时探测 `MAX`）把左表过滤到 1 天子集 `l`，对比 `SELECT COUNT(*) FROM left_1d` 与 `SELECT COUNT(*) FROM left_1d AS l LEFT JOIN right_tbl AS r ON ... AND (<extra_condition>)`；
    - 跨源且带 `extra_condition` 时，自动回退右表唯一性查询并附带提示“跨数据源连表请走 DuckDB 预聚合”。
- **改动指标冒烟预览**：
  - `select_changed_metrics(edit_metrics, active_metrics)` 仅对比计算语义字段（单表比对 `routes` 的 `table_ref`/`expression`/`filter`；复合指标比对 `depends_on_tables`/`depends_on_metrics`/`reference_sql`），忽略纯中文名/说明/同义词修改；
  - 对每条变动单表路由组装 `SELECT (<expression>) AS metric_value, COUNT(*) AS row_count FROM db.tbl WHERE <partition_col> = %s [AND (<default_filter>)] [AND (<route.filter>)]`（无 `partition_column` 时省略分区条件；逻辑视图 `view_sql` 经安全校验后包成 `FROM (<view_sql>) AS _dp_smoke`）。
- **物理类型大类与兼容性矩阵**：
  - 五大类：`numeric`（带精度阶梯 `tinyint < smallint < int < bigint < largeint < float/double/decimal`）、`string`（`char/varchar/text/string` 互扩安全）、`temporal`（`date` 与 `datetime`/`timestamp` 互改视情况：`date → datetime` 仍同属时间类，`datetime → date` 截断时间精度视为不兼容）、`boolean`、`complex`（`array`/`map`/`struct`/`json`/`bitmap`/`hll`/`quantile_state`，仅同基础类型视为兼容）；
  - 跨大类变更（如 `numeric ↔ string`、`temporal ↔ numeric`、`numeric ↔ complex`）与精度收窄（如 `bigint → int`、`decimal → bigint`、`datetime → date`）均判定为 `column_type_changed` 标红 `incompatible`；同大类安全扩容（`varchar(50) → varchar(255)`、`int → bigint`、`decimal(18,2) → decimal(22,6)`、`float → double`）判定为兼容，只刷指纹不标红。

### D5 线上生效快照的列级 AST 追溯与自动消解

- `find_drifted_release_assets(package, drift_events)`：
  - 复用 `linter.py` 的 `parse_safe_expression` / `extract_single_table_columns` / `parse_safe_query` / `extract_table_refs`，额外补充多表 SQL（`VerifiedQueryAsset.sql`、`CompositeMetricAsset.reference_sql`、`JoinAsset.extra_condition`）中针对目标表的列引用提取 helper（按表名/别名解析，含无别名列保守归属，防漏检）；
  - 单表指标命中后沿 `CompositeMetricAsset.depends_on_metrics` 做防环 BFS 向下传递，确保依赖受损基础指标的复合指标同步标红，同表健康指标零株连。
- **三合一入口闭环**：
  - `patrol_schema_drift`：按数据源分批查 `INFORMATION_SCHEMA.COLUMNS`，定位变更表，更新 `warehouse_table_states`，对所有已发布模块的 `active_release` 同步新增 `incompatible` 与自动 `resolved` 已恢复列的告警；
  - `sync_tables(dry_run=False)`：事务内更新完物理快照后，对本次发生删列或类型变更的表顺带刷新 `semantic_drift_issues`；
  - `recheck_table_on_error(table_ref, error_code=..., error_message=...)`：校验属于 `1054`（`Unknown column`）或 `1146`（`Table doesn't exist`）类错误后，单表即时拉取最新结构并更新 `warehouse_table_states` 与 `semantic_drift_issues`；
  - `store.publish()` / `store.rollback()`：在切完 `semantic_active_releases` 的同一事务内，对当前模块的 `active_release` 结合 `warehouse_table_states` 重算活跃漂移——已不再引用死列的旧告警即时标 `resolved`，回滚到仍引用死列的旧版本时自动恢复 `incompatible`。

## Risks / Trade-offs

- **多列复合键在 Doris/MySQL 中的 `COUNT(DISTINCT k1, k2)` 方言差异** → MySQL 支持 `COUNT(DISTINCT k1, k2)`，但 Doris 部分版本对多参 `COUNT(DISTINCT)` 语义与 `NULL` 处理略有差异；统一改用过滤非空键后的 `COUNT(DISTINCT CONCAT_WS('\x1f', CAST(k1 AS CHAR), CAST(k2 AS CHAR)))`（单列直接 `COUNT(DISTINCT k1)`），并在本机 Doris 3.0.5 实库测试中直接验证！
- **`store.py` 在 `publish()`/`rollback()` 联动漂移消解时需避免与 `warehouse_store.py` 循环导入** → 将纯 SQL 对账函数 `reconcile_domain_drift_in_tx(conn, domain_code, package)` 放在无仓储依赖的轻量模块或 `probes.py` / 共享 helper 中，让 `store.py` 与 `warehouse_store.py` 单向复用，保持 100% 零循环依赖。
- **冒烟预览查询可能命中慢表** → 严格强制套最新 1 天分区条件，并完全复用 `WarehouseAdapter` 既有会话 `query_timeout` / `exec_mem_limit` / `max_execution_time` 与并发信号量，单条超时只标单条 `status="error"`，不拖死整批预览。

## Migration Plan

- **升级**：运行 `uv run alembic upgrade head` 应用 `0003` 迁移（仅新建 1 张无外键表 `semantic_drift_issues` 与 2 个索引，对既有 5 张表零改动、零锁表风险）。
- **回退**：执行 `uv run alembic downgrade 0002` 无损删除 `semantic_drift_issues`，既有 Spec 1 与 Spec 2-A 数据与快照 100% 不受影响。
