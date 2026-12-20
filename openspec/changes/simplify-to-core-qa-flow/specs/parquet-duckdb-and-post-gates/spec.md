## ADDED Requirements

### Requirement: 后置双份输出、PII 脱敏与反 SELECT NULL 门禁
每次查询结果落盘后，系统 MUST 生成双份输出：完整数据只写入 Parquet；给大模型看的预览 MUST 截断为至多 40 行，并对 PII 列做脱敏。系统 MUST 拦截用 `SELECT NULL` 或常量列冒充查询结果的情况，并作为可恢复错误回传给模型。

#### Scenario: 大结果集只向模型暴露截断后的脱敏预览
- **WHEN** 查询返回 10,000 行且包含被标记为 PII 的列
- **THEN** Parquet 保存完整结果，模型收到的预览不超过 40 行，PII 列值已脱敏，并附带总行数

#### Scenario: 常量冒充结果被拦截
- **WHEN** 模型提交 `SELECT NULL AS spend` 一类不读取任何真实列的查询
- **THEN** 执行管道返回可恢复错误，且不产出数据对象

## MODIFIED Requirements

### Requirement: Layer 2 统一安全执行入口
系统 MUST 提供薄编排入口 `DataExecutor`，把 `sql-ast-guardrails`、`readonly-warehouse-adapters`、不可变 Parquet 存储、瞬时 `:memory:` DuckDB 和后置门禁串成标准执行管道。任何发往远程数仓的 SQL MUST 按固定顺序执行：「AST 护栏与 RLS 改写 → 适配器 `check_cost` → 只读执行 → 不可变 Parquet 落盘 → 双份输出与反 `SELECT NULL` 后置门禁」。外部调用方 MUST NOT 绕过护栏直接下发未校验的 SQL。

#### Scenario: 端到端通过 DataExecutor 完成单源取数与跨源 DuckDB 二次计算
- **WHEN** 调用方通过 `DataExecutor` 依次对 Doris 与 MySQL 适配器执行带权限上下文的查询，再对产出的两个 `DataObjectMeta` 执行 `run_duckdb_sql`
- **THEN** 两次远程查询都完成 RLS 改写、成本预检、Parquet 落盘与 40 行双份输出，DuckDB 二次计算产出带两个上游 `upstream_ids` 的新 `DataObjectMeta`

## REMOVED Requirements

### Requirement: 后置双份输出、PII 脱敏、空结果三级探针与反 SELECT NULL 门禁
**Reason**: 空结果三级探针会额外发出多条探测 SQL，不属于主链路必需；其余门禁保留。
**Migration**: 由「后置双份输出、PII 脱敏与反 SELECT NULL 门禁」替代；查询结果为空时由模型直接如实说明。
