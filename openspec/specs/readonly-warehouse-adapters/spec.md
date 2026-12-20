# readonly-warehouse-adapters Specification

## Purpose

定义 10% 引擎专属的可插拔只读数仓适配器协议（`WarehouseAdapter`）及 Apache Doris 与 MySQL 首批实现，确保所有远程数仓查询强制只读隔离、受控超时与内存上限、阻断 Doris 外部联邦库穿透、保护凭据密文零泄漏，并在执行前通过各引擎原生 `EXPLAIN` 拦截高风险扫描计划。

## Requirements

### Requirement: 统一可插拔只读数仓适配器协议与安全凭据解密边界
系统 MUST 定义与引擎无关的只读适配器协议 `WarehouseAdapter`，至少暴露方言标识（`dialect`）、连接健康检查（`ping`）、引擎专属物理成本预检（`check_cost`）和受控只读执行（`execute_query`）能力。数据源配置中的密码 MUST 以 `core.CredentialCipher` 加密后的密文形式持有，仅在真正建立底层数据库连接瞬间解密，且配置对象、日志输出、异常堆栈与 `repr` 中 MUST NOT 出现明文密码或连接密文。

#### Scenario: 适配器与数据源配置打印或报错时不泄漏密码明文
- **WHEN** 数据源配置或适配器实例被 `str`/`repr` 序列化，或建连失败抛出异常
- **THEN** 输出文本与异常信息中不包含任何解密后的数据库密码明文

#### Scenario: 凭据解密失败在建连前以 FailClosedError 中止
- **WHEN** 传入无法被当前 `CredentialCipher` 解密的损坏密码密文
- **THEN** 适配器直接向上抛出 `FailClosedError`，不尝试建立数仓连接

### Requirement: 强制只读会话、查询超时、内存隔离与可靠资源回收
所有 `WarehouseAdapter` 实现在执行任何查询前 MUST 在会话层强制设置只读与资源熔断参数，并在 `try/finally` 中确保游标与连接在成功、业务报错或超时异常路径下 100% 释放回连接池或关闭，杜绝连接泄漏：
1. `DorisAdapter` MUST 在会话上应用配置的查询超时（`query_timeout`）、单查询内存上限（`exec_mem_limit`）以及可选的独立资源组（`workload_group`），并禁止执行 `mysql_catalog.*` 等黑名单外部联邦目录查询；
2. `MySQLAdapter` MUST 开启只读事务（`SET SESSION TRANSACTION READ ONLY`）并设置语句超时（`max_execution_time`）；
3. 当底层引擎返回连接瞬断、网络抖动或限流类错误时 MUST 映射为 `RetryableTransientError`；查询超时或超行数上限 MUST 映射为带明确原因的 `RecoverableToolError`（或按安全红线映射 `FailClosedError`），并强制截断或限制单次拉取最大行数（`max_rows`）防止 OOM。

#### Scenario: 查询执行异常或超时时游标与连接可靠释放
- **WHEN** 数仓查询在执行中触发 SQL 错误、超时或超过 `max_rows` 行数上限
- **THEN** 适配器在 `finally` 路径中关闭游标并释放/归还底层连接，再抛出分类后的 `DataPilotError`

#### Scenario: Doris 适配器独立资源组与超时参数在执行前生效
- **WHEN** `DorisAdapter` 执行一条已通过 AST 护栏的只读 SQL
- **THEN** 适配器先在当前会话施加 `query_timeout`、`exec_mem_limit`（及已配置的 `workload_group`），再执行查询并返回列类型元数据与行数据

#### Scenario: MySQL 适配器强制只读会话并限制执行时长
- **WHEN** `MySQLAdapter` 执行一条已通过 AST 护栏的只读 SQL
- **THEN** 适配器先确保会话处于 `READ ONLY` 并设置 `max_execution_time`，防止任何意外写操作或慢查询拖垮只读从库

### Requirement: 引擎专属原生 EXPLAIN 物理成本预检
每个 `WarehouseAdapter` 实现 MUST 在真正执行查询前提供 `check_cost(sql)` 物理成本预检，并将引擎专属解析细节完整收敛在 `data/adapters/` 内部（严禁泄露到 `data/guardrails/`）：
1. `DorisAdapter.check_cost` MUST 执行原生 `EXPLAIN <sql>`，解析输出中的命中分区数（`partitions=<hit>/<total>`）与联接算子；当命中分区数超过配置上限（`max_partitions`）或存在无等值条件的 `NESTED LOOP JOIN` 时 MUST 抛出 `RecoverableToolError`；
2. `MySQLAdapter.check_cost` MUST 执行 `EXPLAIN FORMAT=JSON <sql>`，解析各表访问类型（`access_type`）与估算扫描行数（`rows_examined_per_scan`）；当对超过阈值行数的大表发生 `ALL` 全表扫描且未命中索引时 MUST 抛出 `RecoverableToolError`。

#### Scenario: Doris EXPLAIN 检测到无条件 NESTED LOOP JOIN 或命中分区超限时阻断
- **WHEN** `DorisAdapter.check_cost` 解析到执行计划含 `NESTED LOOP JOIN`（无等值 join conjuncts）或 `partitions=120/365` 超过上限 `max_partitions=90`
- **THEN** `check_cost` 抛出 `RecoverableToolError` 并附带命中分区/连接算子告警，阻止该查询下发计算节点

#### Scenario: MySQL EXPLAIN JSON 检测到大表全表扫描时阻断
- **WHEN** `MySQLAdapter.check_cost` 解析 `EXPLAIN FORMAT=JSON` 发现某表 `access_type == "ALL"` 且估算扫描行数超过配置阈值（如 `max_full_scan_rows`）
- **THEN** `check_cost` 抛出 `RecoverableToolError` 提示补充索引列过滤条件，而小维度表（估算行数低于阈值）的全表扫则合法放行
