# warehouse-metadata-sync Specification

## Purpose

Manages encrypted read-only Apache Doris and MySQL warehouse datasources in PostgreSQL, provides hardened read-only warehouse adapters, performs preview-first table and column metadata synchronization isolated from human-authored semantic assets, and probes objective `MAX(partition_column)` latest data dates (watermarks).

## Requirements

### Requirement: Encrypted read-only datasource management
系统 SHALL 提供只读数仓数据源的加密配置管理能力，将数据源凭据持久化至 PostgreSQL `warehouse_datasources` 表，密码 MUST 使用 `cryptography.fernet.MultiFernet` 加密后以密文存入 `encrypted_password`，严禁明文落库或在常规读取接口中回传明文/密文密码。

主密钥管理 MUST 遵循 Fail-Closed 原则：
- 严禁在代码中内置默认密钥或兜底弱密钥；
- 运行时 MUST 从环境变量 `DATAPILOT_SECRET_KEYS` 读取逗号分隔的一把或多把 Fernet 密钥（首把密钥用于新加密，全部密钥用于解密以支持无停机密钥轮换），并提供 `rotate()` 重加密接口与 `generate_fernet_key()` 生成工具；
- 当 `DATAPILOT_SECRET_KEYS` 未配置、为空、或含非法密钥格式，或解密密文失败时，MUST 抛出 `ConfigurationError`（继承自 `DataPilotError`），且错误信息不得泄露任何密钥或密文内容。

数据源写入 MUST 严格校验：`code` 符合小写标识规范、`engine` 仅允许 `'doris'` 或 `'mysql'`、`port` 在 `1..65535` 范围内、`host` / `database_name` / `username` / `name` 非空白、`options` 为合法连接安全配置。重复保存同一 `code` SHALL 更新连接属性并保留既有 `status`（不自动复活已停用数据源）；启停切换 MUST 通过显式 `disable_datasource()` / `enable_datasource()` 完成，目标不存在时抛出 `NotFoundError`，重复设置同一状态幂等成功。

#### Scenario: 数据源密码加密落库且读取不泄露密码
- **WHEN** 配置了合法 `DATAPILOT_SECRET_KEYS` 后保存数据源 `doris_main`
- **THEN** 数据库 `warehouse_datasources.encrypted_password` 中仅存密文且与明文不等，通过 `get_datasource` 或 `list_datasources` 返回的只读对象不包含密码明文或密文

#### Scenario: 多密钥无缝轮换解密旧密文
- **WHEN** `DATAPILOT_SECRET_KEYS` 更新为 `"<NEW_KEY>,<OLD_KEY>"`
- **THEN** 用 `<OLD_KEY>` 加密存库的旧数据源密码仍可成功解密，调用 `rotate` 或重新保存后密文切换为 `<NEW_KEY>` 加密

#### Scenario: 未配置主密钥时 Fail-Closed 报错
- **WHEN** 未设置 `DATAPILOT_SECRET_KEYS`（或格式非法）并尝试保存或连接数据源
- **THEN** 立即抛出 `ConfigurationError`，不写入数据库且错误消息不暴露密钥片段

#### Scenario: 修改已停用数据源不自动恢复启用
- **WHEN** 先停用数据源 `mysql_billing`，随后更新其 `host` 或 `options`
- **THEN** 连接信息更新成功，但该数据源仍保持 `disabled` 状态，直到显式调用 `enable_datasource`

### Requirement: Safe read-only Doris and MySQL warehouse adapters
系统 SHALL 在 `src/datapilot/data/adapters/` 提供可插拔只读 `WarehouseAdapter` 抽象与 `DorisAdapter`、`MySQLAdapter` 实现，底层基于 `PyMySQL` 通过受控线程池卸载（`asyncio.to_thread`）并受每适配器并发信号量（默认上限 `3`）保护，避免阻塞事件循环或并发打爆数仓。

每次建立连接执行元数据或探针查询前，适配器 MUST 立即施加引擎专属安全约束：
- **`DorisAdapter`**：执行 `SET query_timeout = <int>`（默认 `30` 秒）、`SET exec_mem_limit = <int>`（默认 `2147483648` 字节）及可选安全标识符校验后的 `SET workload_group = <ident>`；强制锁死内部 `internal` Catalog，任何尝试访问外部联邦 Catalog（如 `mysql_catalog.db.tbl`）或传入非 `internal` Catalog 的请求 MUST Fail-Closed 拒绝。
- **`MySQLAdapter`**：执行 `SET SESSION TRANSACTION READ ONLY` 与 `SET SESSION max_execution_time = <ms>`（默认 `15000` 毫秒）。

适配器 MUST 提供只读元数据探查能力：
- 从 `information_schema.tables` 与 `information_schema.columns` 读取表注释、列名、物理类型、可空性及列注释；
- `DorisAdapter` 额外解析 `SHOW CREATE TABLE` 获取精确键模型（`UNIQUE_KEY`、`AGGREGATE_KEY`、`DUPLICATE_KEY`）、有序键列、Doris 特殊列类型（如 `BITMAP`、`HLL`、`QUANTILE_STATE`、`ARRAY<...>`）以及物理分区列（`PARTITION BY RANGE/LIST` 或 `AUTO PARTITION`）；
- `MySQLAdapter` 额外从 `information_schema.key_column_usage`（`PRIMARY`）与 `information_schema.partitions` 获取主键列序与物理分区列。

#### Scenario: Doris 连接器施加会话保护并拦截外部联邦库
- **WHEN** 使用 `DorisAdapter` 查询内部库表与尝试指定 `mysql_catalog.orders` 外部联邦库表
- **THEN** 内部库连接先执行 `SET query_timeout`、`SET exec_mem_limit`（及已配 `workload_group`）再查询；外部联邦库请求被直接拒绝且不向数仓发送业务查询

#### Scenario: MySQL 连接器强制只读事务与超时上限
- **WHEN** 使用 `MySQLAdapter` 执行元数据读取或水位线查询
- **THEN** 会话先行执行 `SET SESSION TRANSACTION READ ONLY` 与 `SET SESSION max_execution_time`，确保无法写入且受超时保护

#### Scenario: Doris SHOW CREATE TABLE 解析复合主键、特殊类型与分区列
- **WHEN** 对包含 `UNIQUE KEY(stat_date, project_id, country)`、`BITMAP` 列与 `PARTITION BY RANGE(stat_date)` 的 Doris 表执行元数据探查
- **THEN** 返回 `key_model="UNIQUE_KEY"`、键列序 `["stat_date", "project_id", "country"]`、`uv_bitmap` 的物理类型识别为 `bitmap`，且 `partition_column="stat_date"`

### Requirement: Preview-first table and column metadata sync
系统 SHALL 提供纯函数规划与存储层单事务执行的表列元数据同步能力，将机器实测物理状态独立存入无外键表 `warehouse_table_states`（含 `table_ref`、`schema_fingerprint`、`columns_snapshot`、`key_model`、`suggested_grain`、`watermark_date`、`schema_synced_at`、`watermark_checked_at`），与人工编辑表 `semantic_assets` 严格解耦。

同步范围与预览约束 MUST 满足：
- **显式选表防误扫**：调用方 MUST 传入非空 `tables`（表名列表）或非空 `prefixes`（表名前缀列表），或显式设置 `all_tables=True`；三者均未指定时 MUST 拒绝执行以防误扫 `tmp_`/`bak_` 临时表。
- **先预览后落库**：`dry_run=True` 时仅连只读数仓与本地 PG 比对并返回完整差异计划 `SyncPlan`（含将新建的表/列初稿、物理列新增/删除/类型变更、将自动停用的消失列、及保留不动的人工字段计数），MUST NOT 对 PostgreSQL 执行任何写入；`dry_run=False` MUST 在单个 PostgreSQL 事务内原子提交全部更新，任一失败整体回滚。

机器初稿生成与人工区保护规则 MUST 满足：
- **首次发现新物理表**：在 `semantic_assets` 生成 `TableAsset` 初稿——`name` 优先取数仓表注释（无注释则取表名）；若识别到物理分区列，则自动填入 `partition_column` 且 `category="business"`，否则 `partition_column=None` 且 `category="dictionary"`；若为复合 `UNIQUE_KEY` / `AGGREGATE_KEY` / 复合 `PRIMARY_KEY`，自动生成 `suggested_grain` 并填入初稿 `grain`，若为 `DUPLICATE_KEY` 或单列代理主键（如单列 `id`）则 `suggested_grain` 留空。
- **首次发现新物理列**：在 `semantic_assets` 生成 `ColumnAsset` 初稿（`name` 优先取数仓列注释，无注释则取列名，`privacy="normal"`）。
- **重同步绝不覆盖人工编辑与逻辑视图**：已存在的 `TableAsset`（含手工编写 `view_sql` 的逻辑视图）与仍存在于数仓的 `ColumnAsset` MUST 保持原内容与原 `status` 纹丝不动（人工修改的中文名、同义词、`conversion_hint`、`unit`、`privacy`、`rls_dimension` 及人工停用状态均不被覆写或复活）。
- **数仓删列标停用不物理删除**：当物理表上原本在 `semantic_assets` 中处于 `active` 状态的 `ColumnAsset` 已从数仓最新列清单中消失时，同步提交 MUST 将其状态更新为 `disabled`（绝不物理删除，保留人工备注，并使后续发布前静态体检自动红牌拦住仍引用该列的指标）。

#### Scenario: 未指定选表过滤条件被拒绝
- **WHEN** 执行表同步时既未传 `tables` 也未传 `prefixes` 且 `all_tables=False`
- **THEN** 同步被拒绝并提示需显式指定表名、前缀或启用全库同步，不写入任何数据

#### Scenario: 首次同步干跑预览不写库，确认后生成初稿与状态快照
- **WHEN** 对尚未接入的新分区表 `ads_google_ads_realtime_daily` 先以 `dry_run=True` 同步，再以 `dry_run=False` 提交
- **THEN** `dry_run=True` 返回新建表/列初稿计划且 `warehouse_table_states` 与 `semantic_assets` 均无新增行；`dry_run=False` 后 `warehouse_table_states` 写入指纹、列快照与 `suggested_grain`，`semantic_assets` 生成 `category="business"`、`partition_column="stat_date"` 的表初稿及全部字段初稿

#### Scenario: 重复同步保留人工中文口径与人工停用字段
- **WHEN** 人工修改了 `cost_micros` 的中文名、同义词、`conversion_hint` 与 `unit`，并手动停用了噪声列 `etl_batch_id`，随后数仓新增 `impressions` 列并再次同步
- **THEN** `semantic_assets` 仅补插 `impressions` 初稿，`cost_micros` 的全部人工字段原封不动，`etl_batch_id` 仍保持 `disabled` 不被自动复活，`warehouse_table_states` 刷新为最新列快照与新指纹

#### Scenario: 数仓删列时旧字段自动停用且发布体检自动红牌拦阻
- **WHEN** 数仓删除表上原本被指标 `ad_spend` 引用的列 `old_cost` 后执行同步并提交
- **THEN** `semantic_assets` 中 `old_cost` 行保留原中文备注但 `status` 变为 `disabled`（未被物理删除），随后对该模块执行 `lint_domain` 或 `publish` 报红牌拦截并指出 `old_cost` 未启用

### Requirement: Objective latest data date watermark probing
系统 SHALL 提供客观轻量的数据水位线探测能力：对已配置 `partition_column` 的物理表执行 `SELECT MAX(<partition_column>)`（对配置了 `view_sql` 且经 `parse_safe_query` 校验安全的逻辑视图执行 `SELECT MAX(<partition_column>) FROM (<view_sql>) AS _dp_wm`），严禁引入拍脑袋的行数百分比阈值猜测批处理完整度。

查询返回的非空极值（`date`、`datetime`、`int`、`str`）MUST 规范化为可读日期字符串（如 `"2026-12-26"`）写入 `warehouse_table_states.watermark_date` 并刷新 `watermark_checked_at`；空表或查得 `NULL` 时写入 `watermark_date=None` 但记录探测时间；未配置 `partition_column` 的表（如字典表）SHALL 跳过探测而不报错。水位线刷新 MUST ONLY 写入 `warehouse_table_states`，严禁修改 `semantic_assets` 的任何内容、操作人或 `updated_at`，确保已导出 YAML 与人工审计记录不受每日刷水位线影响。

#### Scenario: 分区表刷新最新数据日期且不污染语义资产编辑区
- **WHEN** 对配置了 `partition_column="stat_date"` 的业务表刷新水位线，数仓 `MAX(stat_date)` 返回 `2026-12-26`
- **THEN** `warehouse_table_states.watermark_date` 更新为 `"2026-12-26"` 并记录 `watermark_checked_at`，同时 `semantic_assets` 中该表记录的 `updated_by` 与 `updated_at` 保持完全不变

#### Scenario: 无分区列字典表自动跳过且空表安全记为空水位线
- **WHEN** 对同时包含无分区列字典表 `projects` 与空分区表 `ads_empty` 的模块批量刷新水位线
- **THEN** `projects` 被跳过不向数仓发 `MAX` 查询，`ads_empty` 正常记录 `watermark_date=None` 与 `watermark_checked_at`，整体执行无报错
