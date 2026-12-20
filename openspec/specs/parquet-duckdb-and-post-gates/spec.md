# parquet-duckdb-and-post-gates Specification

## Purpose

定义不可变 Zstd Parquet 中间结果外置存储、无状态现拉现毁 `:memory:` DuckDB 跨源二次计算、后置双份输出与高敏列脱敏、空结果三级单条件谓词探针与反 `SELECT NULL` 门禁、全路径必过的确定性 0-Token `answer_numbers` 数字溯源核查，以及 Layer 2 统一编排执行入口。

## Requirements

### Requirement: 不可变 Zstd Parquet 外置存储与数据对象血缘元数据
每次数仓查询或 DuckDB 二次计算产出的全量结果集 MUST 立即写入不可变的 Zstd 压缩 Parquet 文件（按内容或唯一对象 ID 命名，已存在同 ID 文件严禁原地覆盖），并生成符合 `core.DataObjectMeta` 契约的轻量元数据（包含 `obj_id`、`source_kind`、`upstream_ids`、`filter_signature`、`parquet_uri`、完整 `columns` 逻辑类型与三态可加性、`row_count`、`created_at`）。系统 MUST 支持按对象 TTL（过期时间）清理超时 Parquet 文件，同时确保读取器拒绝路径穿越访问存储根目录之外的文件。

#### Scenario: 查询结果落盘为不可变 Zstd Parquet 并产出准确 DataObjectMeta
- **WHEN** 存储服务接收数仓返回的行数据与列元信息并指定 `obj_id`
- **THEN** 系统在受控存储目录下写出 Zstd 压缩的 `.parquet` 文件，返回与真实行数、列名、逻辑类型一致的 `DataObjectMeta`，且再次以同一 `obj_id` 写入时拒绝覆盖

#### Scenario: 路径穿越与越界 URI 读取被安全拒绝
- **WHEN** 调用方尝试通过包含 `..` 或指向存储根目录之外路径的 `parquet_uri` 读取数据对象
- **THEN** 存储服务立即抛出 `FailClosedError` 拒绝读取

### Requirement: 无状态瞬时内存 DuckDB 跨源二次计算
`DuckDB` 二次计算引擎 MUST 彻底无状态：严禁在进程中常驻长生命周期 DuckDB 连接或跨请求保留临时表。每次调用 `run_duckdb_sql` MUST：
1. 先经 AST 护栏校验该 SQL 为单条只读 `SELECT`/`WITH` 查询，且禁止调用外部文件读取或写操作函数（如 `read_csv`、`read_parquet`、`read_json`、`COPY`、`ATTACH`、`EXPORT`），仅允许引用调用方显式授权传入的 `DataObjectMeta` 对象 ID；
2. 现拉全新 `:memory:` DuckDB 实例，强制施加 `memory_limit`、线程上限与 `enable_external_access = false` 锁死外部文件系统与网络访问，并仅将通过 `ParquetStore` 越界校验的白名单 `DataObjectMeta` 数据以只读视图（视图名为 `obj_id`）注册进当前实例；
3. 执行二次计算（如跨 Doris 与 MySQL 结果集 Join 或双事实表分开聚合关联），将全量结果写入新的不可变 Zstd Parquet 文件并记录 `upstream_ids` 为参与计算的上游 `obj_id` 列表，最后在 `finally` 块中立即关闭销毁 `:memory:` 实例。

#### Scenario: 跨 Doris 与 MySQL 的两个 Parquet 数据对象经瞬时 DuckDB 完成 Join 并保留血缘
- **WHEN** 传入来自 Doris 的 `obj_realtime` 与来自 MySQL 的 `obj_projects` 两个 `DataObjectMeta` 以及一条只读 Join SQL
- **THEN** 引擎在全新 `:memory:` DuckDB 实例中注册视图并计算结果，产出新的不可变 Parquet 与 `DataObjectMeta(source_kind="duckdb", upstream_ids=("obj_realtime", "obj_projects"))`，且调用结束后连接彻底销毁

#### Scenario: DuckDB SQL 尝试读取宿主机任意文件或访问未注册对象时被拦截
- **WHEN** DuckDB SQL 包含 `SELECT * FROM read_parquet('/etc/passwd')`、`COPY ... TO ...` 或引用未传入的视图名
- **THEN** 执行在 AST 校验或视图白名单阶段立即被拦截并抛出对应 `FailClosedError` / `RecoverableToolError`，绝不访问外部文件系统

### Requirement: 后置双份输出、PII 脱敏、空结果三级探针与反 SELECT NULL 门禁
所有查询结果在交付给上层模型与前端前 MUST 通过确定性后置门禁：
1. **双份输出（Dual Output）**：面向模型上下文的预览负载 MUST 截断为最多前 40 行、单格字符串不超过 200 字符、总文本受 8,000 字符上限保护，同时保留全量行数、列摘要与指向全量数据的 `DataObjectMeta`；
2. **高敏列展示脱敏**：若因管理配置显式允许脱敏视图读取标记为 `pii_columns` 的列，预览与导出层 MUST 对该列值执行不可逆掩码脱敏，严禁明文进入 LLM 上下文；
3. **反 `SELECT NULL` 门禁**：若查询结果仅含全 `NULL` 凑数行（且原 SQL 存在无表常量 `SELECT NULL` 特征），MUST 拦截并抛出 `RecoverableToolError` 防止模型伪造空壳结果；
4. **0 行结果三级单条件谓词探针**：当数仓 SQL 返回 0 行时，系统 MUST 基于原 SQL 的顶层 `WHERE` 简单等值/集合谓词自动生成最多 3 条受控只读单条件探测建议/探针（同样过护栏且带 `LIMIT 1`），定位具体是哪一个筛选条件（如字面量大小写、日期范围或枚举值失配）导致结果为空，帮助上层诚实解释或精准修正。

#### Scenario: 大结果集双份输出严格截断 LLM 预览且全量落 Parquet
- **WHEN** 数仓查询返回 500 行且包含 500 字符长的文本列
- **THEN** 全量 500 行无损写入 Parquet 文件，而返回给 LLM 的预览结构仅包含前 40 行、超长单元格截断至 ≤ 200 字符，且总序列化字符数 ≤ 8,000

#### Scenario: 返回 0 行结果时自动运行三级单条件探针定位空过滤条件
- **WHEN** 带 `project_id = 5 AND country_code = 'indonesia' AND stat_date BETWEEN ...` 的查询返回 0 行
- **THEN** 后置探针对单条件分别执行受控 `LIMIT 1` 探查（最多 3 个谓词），诊断出 `country_code = 'indonesia'` 命中 0 行（而其余条件有数据）并附带在结构化结果中

#### Scenario: 伪造数据的 SELECT NULL 常量查询被拦截
- **WHEN** 模型提交无数据源支撑的 `SELECT NULL AS cost, NULL AS cpi` 凑数查询
- **THEN** 后置门禁识别为无有效数据支撑的空壳结果并抛出 `RecoverableToolError`

### Requirement: 全路径强制执行的 0-Token 数字溯源核查
系统 MUST 提供确定性、零大模型 Token 消耗的 `verify_answer_numbers(answer_text, data_objects)` 数字溯源核查器（覆盖快路径与慢路径）：
1. 从待交付正文 `answer_text` 中提取所有业务数值（支持千分位逗号、正负号、小数、百分比 `%`、货币符号，并自动排除日期如 `2026-12-18`、明确标注的 ID/版本号如 `project_id = 5`、`v3.5.1`、`Top 5`、序号等非指标数字）；
2. 从关联的 `DataObjectMeta` 对应 Parquet 全量单元格自动构建允许数值集合，覆盖原始单元格值、常见单位/百分数缩放等价（如 `0.1523` 与 `15.23%`）、浮点四舍五入容差，以及单步跨行/跨列派生值（列求和、均值、两行差值与环比百分比变化）；
3. 返回结构化核查结果（`passed`、逐个数字的溯源命中证据或未溯源离群清单 `ungrounded_numbers`），并在发现无法溯源的幻觉数字时提供确定性降级格式化摘要函数，保证最终交付绝不出现编造数字。

#### Scenario: 正文引用原始单元格值及合法派生百分比变化全部通过溯源
- **WHEN** 正文引用了查询结果表中的精确消耗 `11,907.52`、四舍五入后的 `1.2%`（表内为 `0.0119`）以及由表内两行计算出的环比变化 `+12.5%`
- **THEN** `verify_answer_numbers` 判定 `passed == True` 且 `ungrounded_numbers` 为空

#### Scenario: 正文编造不在数据对象及派生集合中的数字被 0-Token 揪出
- **WHEN** 底层数据对象的总消耗为 `11,907.52`，而正文声称总消耗为 `18,500.00`
- **THEN** `verify_answer_numbers` 判定 `passed == False`，在 `ungrounded_numbers` 中精确标出 `18500.0`，并可生成仅含真实表内数值的确定性降级摘要

### Requirement: Layer 2 统一安全执行入口
系统 MUST 提供薄编排入口 `DataExecutor`，将 `sql-ast-guardrails`、`readonly-warehouse-adapters`、不可变 Parquet 存储、瞬时 `:memory:` DuckDB 与后置门禁串联为标准执行管道：任何发往远程数仓的 SQL MUST 按固定顺序经过「AST 护栏与 RLS 改写 → 适配器 `check_cost` → 只读执行 → 不可变 Parquet 落盘 → 双份输出与空结果/反作弊后置门禁」，绝不允许外部调用方绕过护栏直接下发未校验 SQL。

#### Scenario: 端到端通过 DataExecutor 完成单源取数与跨源 DuckDB 二次计算
- **WHEN** 调用方通过 `DataExecutor` 依次对 Doris 与 MySQL 适配器执行带权限上下文的查询，再对产出的两个 `DataObjectMeta` 执行 `run_duckdb_sql`
- **THEN** 两次远程查询均完成 RLS 改写、成本预检、Parquet 落盘与 40 行双份输出，DuckDB 二次计算产出带双上游血缘的新 `DataObjectMeta` 且通过 0-Token 数字溯源核查
