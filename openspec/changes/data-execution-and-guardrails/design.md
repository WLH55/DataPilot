## Context

详见 `proposal.md` 的背景动机与 `specs/` 下的三份能力规格。目前 `src/datapilot/core/` 的全局契约与安全基座（`UserContext`、`TableGrant`、`RowFilter`、`CredentialCipher`、`DataObjectMeta`、`ColumnMeta`、`Additivity`、`FailClosedError`、`RecoverableToolError`、`RetryableTransientError`）已实现并通过全部离线门禁，同时 `deploy/test-warehouse/` 已就绪隔离的 MySQL 8.2 + Apache Doris 3.0 测试数仓。

根据 `AGENTS.md` 与 `.opencodereview/rule.json`：
- `src/datapilot/data/guardrails/` 与 `src/datapilot/data/adapters/` 均为必须逐行审查的**🔴红区**；
- `data/guardrails/` 严禁导入任何数仓驱动（`pymysql`/`aiomysql`/`psycopg`）或 `datapilot.data.adapters`，且严禁出现引擎名分支特判；
- 本次变更面向渐进式开发与后续蜂群并行施工，必须预先锁定模块间接口契约与零冲突文件边界，使 3 条并行子轨互不干扰且首次汇合即可编译跑通。

## Goals / Non-Goals

**Goals:**
- 交付完整、零 PG / 零 LLM 依赖的 Layer 2 数据执行与安全护栏包（`src/datapilot/data/`），所有 L1 单元测试可在离线环境秒级实跑真实 `sqlglot` AST、真实 Parquet 文件与真实瞬时 `:memory:` DuckDB。
- 严格划分 3 条零文件冲突的并行实现边界（`guardrails/`、`adapters/`、`storage + duckdb + post_gates`）+ 1 个薄编排入口（`executor.py`），并锁定跨轨共享的强类型数据结构与 Protocol。
- 在安全底线上坚持默认拒绝（Fail-Closed）：任何写操作、多语句、危险函数、未授权表、联邦黑名单目录、禁查列或 PII 侧信道引用一律在执行前熔断；RLS 100% 采用物理表节点子查询包裹替换；DuckDB 全程在 `enable_external_access=false` 下通过零拷贝 Arrow 视图执行。
- 兼容真实分析场景 SQL（含 Doris `LATERAL VIEW EXPLODE`、`INT YYYYMMDD` 与 `DATE` 双格式分区键、CTE 别名遮蔽、CTE 上游 `SELECT *`，以及 1:1 完整复合主键双事实表关联），避免护栏误杀合法查询。

**Non-Goals:**
- 不实现 PostgreSQL 17 持久化连接池、Alembic 迁移、语义层混合检索或 DDL 轻量起草器（归属下一步 `db-semantic-and-llm-foundation`）。
- 不实现按需无网络 Docker 容器 Python 沙箱（`sandbox/`，延后至核心 MVP 跑通后独立交付）。
- 不在 `src/datapilot/data/` 中硬编码任何 `tianji_bi` 物理表名、微元换算比例、归因成熟天数或具体业务公式。
- 不实现 SQL 缓存的 PG 持久化后端，仅在 `guardrails/` 提供确定性缓存 Key 计算与“缓存命中强制重过护栏”的纯函数门禁。

## Decisions

### 1. 模块边界划分与蜂群并行轨道设计
- **决策**：将 `src/datapilot/data/` 切分为 3 条完全互不修改同一文件的并行轨 + 1 个薄汇合入口：
  - **Track A（🔴 红区 — AST 护栏）**：`src/datapilot/data/guardrails/`
    - `models.py`：`TableGuardrailSpec`、`GuardrailContext`、`GuardrailResult`、`SqlCacheEntry`。
    - `engine.py`：四道通用 AST 护栏主函数 `validate_and_rewrite_sql(sql, ctx)`、DuckDB 专用只读校验 `validate_duckdb_sql(sql, allowed_obj_ids)` 及缓存 Key 计算与重验门禁。
    - `__init__.py`：公共导出。
  - **Track B（🔴 红区 — 只读数仓适配器）**：`src/datapilot/data/adapters/`
    - `base.py`：`WarehouseConnectionConfig`（仅持密文密码 + 防泄漏 `__repr__`）、`CostCheckResult`、`RawQueryResult`、`WarehouseAdapter` Protocol、底层驱动异常到三档 `DataPilotError` 的统一映射。
    - `doris.py`：`DorisAdapter`（`PyMySQL` + `asyncio.to_thread`、会话超时/内存/`workload_group`、原生 `EXPLAIN` 分区命中与 `NESTED LOOP JOIN` 解析）。
    - `mysql.py`：`MySQLAdapter`（`PyMySQL` + `asyncio.to_thread`、只读事务/`max_execution_time`、`EXPLAIN FORMAT=JSON` 全表扫解析）。
    - `__init__.py`：公共导出。
  - **Track C（🟡 黄区 — 状态外置、瞬时 DuckDB 与后置门禁）**：
    - `src/datapilot/data/storage.py`：`ParquetStore`（不可变 Zstd Parquet 原子写入、防路径穿越读取、列类型推导、TTL 清理）。
    - `src/datapilot/data/duckdb_engine.py`：`DuckDBEngine`（全程 `enable_external_access=false` 的现拉现毁 `:memory:` 实例 + Arrow 零拷贝注册白名单 `DataObjectMeta` + 血缘输出）。
    - `src/datapilot/data/post_gates.py`：`DualOutputPreview`、40 行/200 字符/8000 字符截断与 PII 脱敏、反 `SELECT NULL` 检测、0 行三级单条件谓词探针规划与解析、0-Token `verify_answer_numbers` 及确定性降级摘要。
  - **Track D（薄汇合与边界强化）**：
    - `src/datapilot/data/executor.py`：`DataExecutor` 编排器，将 Track A/B/C 串联为不可绕过的标准执行管线，并复用 `post_gates` 执行 0 行探针。
    - `src/datapilot/data/__init__.py`：统一导出。
    - `tests/unit/test_architecture_boundaries.py`：在原有导入黑名单基础上，新增针对 `data/guardrails/` 源码的 AST 检查，拦截任何引擎名特判比较（如 `dialect == "doris"` / `engine == "mysql"`）。
- **备选方案对比**：
  - *把所有代码堆在 `data/` 根目录的 2 个大文件中*：放弃，既不利于蜂群并行开发（频繁冲突），也会模糊红区与黄区的审查边界。
  - *每个小规则拆成一个文件（20+ 碎片文件）*：放弃，违背高代码密度与控制逐行审查负担原则。

### 2. 护栏元数据契约与严格分层异常策略
- **决策**：在 `guardrails/models.py` 定义冻结不可变（`frozen=True, extra="forbid"`）的 `TableGuardrailSpec` 与 `GuardrailContext`，使 `data/guardrails/` 彻底解耦于尚未实现的 `semantic/` 与 `db/`：
  - `TableGuardrailSpec` 包含：`table_fqn`、`table_role: Literal["fact", "dimension"]`、`primary_key: tuple[str, ...]`、`partition_column: str | None`、`partition_format: Literal["date", "int_yyyymmdd"] = "date"`、`max_partition_span_days: int = 90`、`column_additivity: dict[str, Additivity]`、`time_columns: frozenset[str]`、`required_filters: tuple[RowFilter, ...]`。
  - **严格两档异常分工**：
    - `FailClosedError`（安全红线立即止损）：多语句、任何非只读语句/写操作、危险系统函数、黑名单联邦目录（如 `mysql_catalog.*`）、未授权物理表、任何子句中引用未授权列或 `pii_columns`。
    - `RecoverableToolError`（携带结构化改写提示，供上层局部重试 ≤3 次）：SQL 语法错误、`Not-in-View`（已授权但未检索的表）、对物理表使用 `SELECT *`、漏分区/函数包裹分区列/分区跨度超限/分区混入 `OR`、`non_additive` 列用 `AVG`/`SUM`、`semi_additive` 列跨多天沿时间 `SUM`、缺少必带过滤条件、非 1:1 复合主键对齐的双事实表直接 JOIN。
- **备选方案对比**：
  - *护栏自动用正则或 AST 魔改 `DATE_FORMAT(stat_date, '%Y-%m') = '2026-11'` 为 `BETWEEN`*：放弃，日期函数组合变化繁多，硬猜改写极易悄无声息改错语义；确定性拦截并给出结构化提示让模型重写出裸列 `BETWEEN` 更简单、可靠且透明。
  - *允许禁查列先抛 `RecoverableToolError` 让模型重试*：放弃，面对提示词注入或排序侧信道探测时应直接止损，避免模型反复试探权限边界。

### 3. 基于 `traverse_scope` 的子查询包裹式 RLS 与真实语法兼容
- **决策**：
  - 使用 `sqlglot.parse(sql, read=ctx.dialect)` 严格校验仅产出 1 棵语句树，且根节点必须为 `exp.Select` / `exp.Union` / `exp.Intersect` / `exp.Except`（`WITH` 语句在 `sqlglot` 中挂载于顶层查询的 `with_` 属性上）。遍历整棵树拦截任何嵌套写语句、`exp.Into` 文件导出以及黑名单危险函数（大小写不敏感匹配 `sleep`、`benchmark`、`load_file`、`sys_eval`、`read_csv`、`read_parquet`、`read_json`、`read_text`、`glob`、`copy` 等）。
  - 使用 `sqlglot.optimizer.scope.build_scope(tree)` + `traverse_scope(tree)` 精确区分物理 `exp.Table` 与 CTE 别名：
    - 先解析每个物理表的 `catalog`（拦截 `forbidden_catalogs`）与规范化表名（同时匹配 `db.table` 或无库名 `table`，优先精确匹配 `table_grants` 键），逐一校验授权与 `visible_tables`；
    - 校验物理表上的 `exp.Star`（允许对同查询 CTE/派生表执行 `SELECT *`，但拦截直接针对物理表的 `SELECT *` / `t.*`）；
    - 对作用域内全部 `exp.Column`（覆盖 `SELECT` / `WHERE` / `JOIN` / `GROUP BY` / `HAVING` / `ORDER BY` / `WINDOW` / `QUALIFY`）解析所属源表并校验列名 ∈ `allowed_columns` 且 ∉ `pii_columns`；多表作用域中未加表别名的列按所属表元数据唯一归属，若仍无法归属且触及任一表的禁查列或 PII 列立即 `FailClosedError`，无歧义则要求加表前缀（`RecoverableToolError`）；
    - 将每个物理 `exp.Table` 整节点替换为 `exp.Subquery`，内部为显式投影的 `SELECT <sorted(allowed_columns - pii_columns)> FROM <orig_table> [WHERE <row_filters AND>]`，别名保留原表别名（无别名则使用原物理表名），并将原 `exp.Table` 上可能挂载的 `laterals`（如 Doris `LATERAL VIEW EXPLODE(...)`）保留迁移至外层 `exp.Subquery` 或 `From` 节点，确保重写后在 `sqlglot` 目标方言生成合法 SQL。
- **备选方案对比**：
  - *向原 SQL `WHERE` 直接追加 `AND project_id IN (...)`*：严禁（ADR-05 红线），会被 `OR`、CTE、`UNION ALL`、`LEFT JOIN` 穿透。
  - *RLS 包裹子查询内部用 `SELECT * FROM tbl WHERE ...`*：放弃，显式投影 `allowed_columns - pii_columns` 构成双重列级纵深防御，即便外层发生意外也绝不带出未授权列。

### 4. 顶层合取分区裁剪与主键感知 Chasm Trap 防扇出
- **决策**：
  - **分区裁剪**：针对作用域内声明了 `partition_column` 的物理表，仅递归展平当前作用域 `WHERE` 顶层 `exp.And` 合取项（绝不进入 `exp.Or` 或 `exp.Not`）。仅认可左/右直接为裸列 `exp.Column`（未嵌套任何 `exp.Func` / `exp.Cast`）的 `EQ`、`IN`、`BETWEEN` 或成对 `GTE`/`GT` + `LTE`/`LT` 谓词；对 `date`（`'YYYY-MM-DD'`）与 `int_yyyymmdd`（`20260721`）字面量统一解析为 `datetime.date` 并计算包含首尾的天数跨度，超过 `max_partition_span_days` 即抛 `RecoverableToolError`。
  - **三态可加性**：在作用域聚合函数遍历中，若 `exp.Avg` 或 `exp.Sum` 参数引用 `Additivity.NON_ADDITIVE` 列则拦截；若 `exp.Sum` 参数引用 `Additivity.SEMI_ADDITIVE` 列且该作用域的 `GROUP BY` 未包含该表声明的 `time_columns` / `partition_column`（且 `WHERE` 未将该时间列锁定为单日等值），则判定为沿时间求和并拦截。
  - **主键感知防扇出**：若单个 `SELECT` 作用域直接包含 ≥2 个 `table_role == "fact"` 的物理表（排除已通过 `GROUP BY` / `DISTINCT` 预聚合的 CTE 或子查询源），提取它们之间 `JOIN ON` 的等值列对集合；仅当等值连接键完整覆盖双方声明的非空 `primary_key`（1:1 粒度精确对齐，如 7 键同粒度补充表）时放行，否则抛 `RecoverableToolError("CHASM_TRAP_FANOUT")` 提示按桥接键去重或分 CTE 预聚合。
- **备选方案对比**：
  - *一刀切禁止任何两张事实表直接 JOIN*：放弃，会误杀同粒度 1:1 复合主键关联的合法业务查询（例如同 7 维主键的日表与 D7 归因扩展表）。

### 5. `WarehouseAdapter` 凭据隔离、资源回收与引擎专属成本预检
- **决策**：
  - 底层统一采用 `PyMySQL`（兼容 MySQL 8.x 与 Apache Doris MySQL 协议），通过受控 `asyncio.to_thread` 暴露 `async` 接口供未来 FastAPI / LangGraph 异步链路直接调用，不阻塞事件循环。
  - `WarehouseConnectionConfig` 仅保存 `encrypted_password: str`（由 `core.CredentialCipher` 加密），仅在 `_open_connection()` 内临时解密传入 `pymysql.connect()` 后不落成员变量；异常捕获层剥离凭据，防止回溯泄漏密码。
  - 每次 `ping` / `check_cost` / `execute_query` 均使用 `try/finally` 关闭游标与连接；`execute_query` 使用 `cursor.fetchmany(max_rows + 1)` 流式拉取并在超出 `max_rows` 时提前截断或按策略报错，严禁 `fetchall()` 无界拉爆内存。
  - `DorisAdapter.check_cost` 解析 `EXPLAIN <sql>` 文本，用确定性规则提取所有 `partitions=<hit>/<total>` 累加校验 `hit <= max_partitions`，并检测 `NESTED LOOP JOIN` 块是否存在 `equal join conjuncts`（缺失即判定为无条件笛卡尔/嵌套循环连接并拦截）。
  - `MySQLAdapter.check_cost` 解析 `EXPLAIN FORMAT=JSON <sql>` 返回的 JSON 树，递归遍历所有 `table` 对象：仅当 `access_type == "ALL"` 且 `rows_examined_per_scan > max_full_scan_rows` 时阻断，避免误杀几百行的小配置/枚举维度表。
- **备选方案对比**：
  - *引入 `aiomysql` 异步驱动*：放弃，`aiomysql` 长期维护迟缓且对 Doris 协议细节兼容性不如 `PyMySQL`（详见 `docs/08`）。
  - *在 `guardrails/` 内直接调 `EXPLAIN`*：严禁，破坏 90% 通用无 I/O AST 护栏与 10% 引擎适配器的架构边界。

### 6. 不可变 Parquet、零外部访问瞬时 DuckDB 与 0-Token 后置门禁
- **决策**：
  - **零拷贝安全 DuckDB**：`DuckDBEngine` 在调用时先通过 `ParquetStore.read_arrow_table(meta)`（已做根目录防穿越校验）在 Python 侧用 `pyarrow.parquet` 读取白名单数据对象的 Arrow Table；随后以 `duckdb.connect(":memory:", config={"enable_external_access": "false", "memory_limit": ..., "threads": ...})` 创建实例，通过 `conn.register(obj_id, arrow_table)` 零拷贝注册只读视图，在 `finally` 中 `conn.close()` 立即销毁。这样 **DuckDB 实例从诞生到销毁全程处于 `enable_external_access=false`**，彻底消除任何读取外部文件或 URL 的时间窗口。
  - **不可变 Parquet**：`ParquetStore.write_rows(...)` 以 Zstd 压缩先写同目录临时文件再以独占方式重命名至 `<base_dir>/<obj_id>.parquet`（若目标已存在则抛 `FailClosedError` 保证不可变性），依据 Arrow Schema 自动映射 `LogicalDataType`（结合外部传入的 `column_additivity` 映射生成完整 `DataObjectMeta`）。
  - **后置门禁（`post_gates.py`）**：
    - `build_dual_output(...)`：生成面向 LLM 的 `DualOutputPreview`（最多 40 行、单格 ≤ 200 字符、总文本 ≤ 8,000 字符），对 `pii_columns` 执行掩码（如保留首尾或全 `***`）。
    - `check_select_null_cheat(...)`：结合 AST 是否包含物理/虚拟表引用，拦截无表常量 `SELECT NULL` 凑数行。
    - `build_zero_row_probes(safe_sql, dialect, max_probes=3)`：从原查询顶层 `WHERE` 提取最多 3 个简单原子谓词生成 `SELECT 1 FROM <table> WHERE <pred> LIMIT 1` 探针 SQL，由 `DataExecutor` 经同一护栏+适配器执行，诊断精确失配条件。
    - `verify_answer_numbers(answer_text, tables_or_metas, store)`：提取正文指标数值（跳过日期、版本号、`ID = N`、`Top N`、`D0~D30` 等非指标数字），与 Parquet 单元格原始数值、百分数等价（`×100` / `÷100`）、单步列求和/均值及两行差值/环比变化集合比对（支持可配置浮点容差），输出 `NumberGroundingReport` 与 `format_grounded_fallback_summary(...)`。
- **备选方案对比**：
  - *在 DuckDB 内先打开 `enable_external_access=true` 用 `read_parquet` 建视图再关闭*：放弃，在安全模型上不如 Python 侧校验路径后用 Arrow 零拷贝 `conn.register()` 全程锁死 `enable_external_access=false` 彻底。
  - *用小模型做数字核对*：放弃，违背 ADR-05 全路径 0-Token、~10ms 确定性溯源原则。

## Risks / Trade-offs

- **[Risk] `pyarrow` / `sqlglot` 在严格 `mypy`（`disallow_untyped_defs = true`）下可能存在部分第三方存根缺失** → **Mitigation**：在 `[dependency-groups].dev` 引入 `types-PyMySQL`，仅对确无完整存根的底层包（如 `pyarrow.*`）在 `pyproject.toml` 配置局部 `[[tool.mypy.overrides]]`，严禁放宽仓库自身的 `disallow_untyped_defs` 或滥用全局 `# type: ignore`。
- **[Risk] `sqlglot` 对 `LATERAL VIEW EXPLODE` 与多层嵌套子查询改写可能存在方言序列化边角差异** → **Mitigation**：在 `tests/unit/test_sql_guardrails.py` 中直接纳入 Doris `LATERAL VIEW EXPLODE`、`ARRAYS_OVERLAP`、CTE+`UNION ALL`+`LEFT JOIN`、7 键双事实表关联与 Chasm Trap 对抗样本做真实 `sqlglot` 解析+再解析（round-trip）校验，并在 L2 实库测试中于 Docker Doris 3.0 / MySQL 8.2 上真跑改写后的 SQL。
- **[Risk] `verify_answer_numbers` 的规则提取可能把极少数业务文案中的自然数字误判为指标，或遗漏复杂多步心算数字** → **Mitigation**：覆盖主流业务派生（求和、均值、差值、环比%、百分数换算与四舍五入容差）与明确的非指标上下文过滤（日期、ID、版本号、排名），并在不通过时结构化返回具体离群数字供 Agent 自我修正 1 次，兜底使用确定性数据摘要，保证绝不静默放行数字幻觉。
- **[Risk] Layer 2 整体包含 3 个子能力，总代码体量高于 400 行单 PR 建议线** → **Mitigation**：按 3 条零文件冲突轨道（`guardrails/`、`adapters/`、`storage+duckdb+post_gates`）+ 薄 `executor.py` 组织实施与审查；两个红区目录各自保持紧凑高密度，提交前执行 `ocr delegate` 初审与全量离线门禁，并在 PR 中明确标注红区文件与对应红队测试证据。
