# Design

## Context

- 动机与边界见 [proposal.md](./proposal.md)；行为契约见 `specs/warehouse-metadata-sync/spec.md` 与 `specs/semantic-governance-tools/spec.md`。
- 现状：`src/datapilot/core/` 仅含 `errors.py`；`src/datapilot/data/` 仅含 `__init__.py`；`src/datapilot/db/` 含 `tables.py`（3 张语义表）与 Alembic `0001` 迁移；`src/datapilot/semantic/` 已实现 Spec 1 全套模型、存储、体检、影响面、YAML 读写与 CLI。
- 架构红线（由 `tests/unit/test_architecture_boundaries.py` 强制门禁）：
  - `core/` 仅允许导入标准库 + `cryptography`、`pydantic`、`pydantic_settings`；
  - `data/guardrails/` 禁写 `doris`/`mysql` 分支与导入适配器（本 change 的引擎差异全部收敛在 `src/datapilot/data/adapters/`）；
  - 全局禁用 `asyncpg`、`sqlalchemy.orm`、`langchain`；
  - `pyproject.toml`、`src/datapilot/core/security.py`、`src/datapilot/db/`、`src/datapilot/data/adapters/` 均属 `.github/risk-rules.json` 的 `risk:red` 路径，实现并通过本地验证后须拉起独立子 Agent 审阅红区与业务语义边界。

## Goals / Non-Goals

**Goals:**
- 以最小依赖引入 `cryptography` 与 `pymysql`，实现零明文密码落库、可轮换主密钥、且离线可全覆盖单测的只读数仓连接底座。
- 机器探查状态（`warehouse_table_states`）与人工语义资产（`semantic_assets`）物理分表，彻底消除每日刷水位线污染人工审计时间或与 YAML 导入导出打架的问题。
- 表结构同步严格遵循“先选表过滤 + `dry_run` 预览差异 → 单事务原子落库”，纯函数规划与 PG 持久化解耦，方便高速离线单测。
- 除 CI 必跑离线单测外，提供针对本机 Docker Doris（`127.0.0.1:19030`）的 `@pytest.mark.integration` 实库验证。

**Non-Goals:**
- 实库 `JOIN` 右表唯一性探针、发布前改动指标 1 天分区冒烟试算、三合一改表漂移与已发布快照列级 `incompatible` 运行时阻断（全部留给紧接的 **Spec 2-B**）。
- `EXPLAIN` 物理成本预检、全量查询落 Parquet 与 DuckDB 二次计算（留给 **Spec 4**）。
- `content_hash` 与 `halfvec` 向量索引刷新（留给 **Spec 3**）。
- 治理后台 REST API 与前端向导界面（留给 **Spec 5**）。

## Decisions

### D1 模块布局与依赖方向

| 路径 | 风险分级 | 职责 |
| :--- | :---: | :--- |
| `src/datapilot/core/errors.py` | 常规 | 增补 `ConfigurationError(DataPilotError)` |
| `src/datapilot/core/security.py` | `risk:red` | `PasswordCipher`（基于 `MultiFernet`）、`generate_fernet_key()`；仅依赖标准库与 `cryptography` |
| `src/datapilot/db/tables.py` + `migrations/versions/rev_0002_warehouse_sync_and_watermark.py` | `risk:red` | 新增 `warehouse_datasources` 与 `warehouse_table_states` 两张 SQLAlchemy Core 表定义与 Alembic `0002` 迁移 |
| `src/datapilot/data/adapters/base.py` | `risk:red` | `WarehouseAdapter` 抽象基类、连接配置与物理元数据模型（`DatasourceOptions`、`PhysicalColumnInfo`、`PhysicalTableSchema`）、受控标识符校验与 `asyncio.Semaphore` 并发保护 |
| `src/datapilot/data/adapters/doris.py` | `risk:red` | `DorisAdapter`（`PyMySQL` + 会话超时/内存/`workload_group` + `internal` Catalog 硬锁 + `SHOW CREATE TABLE` 解析 + `MAX` 水位线查询） |
| `src/datapilot/data/adapters/mysql.py` | `risk:red` | `MySQLAdapter`（`PyMySQL` + `TRANSACTION READ ONLY` / `max_execution_time` + 主键/分区元数据读取 + `MAX` 水位线查询） |
| `src/datapilot/semantic/sync.py` | 常规 | 纯函数：结构指纹 `compute_schema_fingerprint`、复合主键粒度草稿 `build_suggested_grain`、选表过滤校验、`plan_table_sync` 同步差异规划与水位线值格式化 |
| `src/datapilot/semantic/warehouse_store.py` | 常规 | 独立仓储 `WarehouseSyncStore`：数据源 CRUD（含密文加解密隔离）、单事务原子 `sync_tables(dry_run=...)`、`get_table_state`/`list_table_states` 与 `refresh_watermarks(...)`（与 `SemanticAssetStore` 职责分家，无 Mixin 继承） |
| `src/datapilot/semantic/cli.py` | 常规 | 新增 `generate-key`、`datasource-set`/`list`/`disable`/`enable`、`sync`、`watermark` 子命令 |

新增依赖：`cryptography>=44.0.0`、`pymysql>=1.1.1`，开发依赖组新增 `types-PyMySQL`（供 `mypy` 严格类型检查）。

### D2 `MultiFernet` 主密钥管理与零凭据泄露

- 主密钥仅从环境变量 `DATAPILOT_SECRET_KEYS` 读取（支持逗号分隔多把密钥，例如 `<NEW_KEY>,<OLD_KEY>`，自动去首尾空白并忽略空段）。
- 未设置、全空白或任一密钥不是合法 32 字节 urlsafe base64 Fernet 密钥时，立即抛出 `ConfigurationError`（Fail-Closed），严禁提供默认密钥或自动写入本地密钥文件。
- `PasswordCipher` 内部包装 `cryptography.fernet.MultiFernet`：
  - `encrypt(plaintext: str) -> str`：首把密钥加密（空密码同样加密为密文，确保 `encrypted_password` 恒为非空密文）；
  - `decrypt(ciphertext: str) -> str`：依次尝试密钥环解密，捕获 `InvalidToken` 后转换为 `ConfigurationError("无法解密数据源密码，请检查 DATAPILOT_SECRET_KEYS")`（绝不将密文或密钥写入异常消息或日志）；
  - `rotate(ciphertext: str) -> str`：重加密至当前主密钥。
- `StoredDatasource` 只读模型仅包含非敏感字段（`code`、`name`、`engine`、`host`、`port`、`database_name`、`username`、`options`、`status`、`updated_by`、`updated_at`），不承载 `password` 或 `encrypted_password`；仅在构造适配器连接时由内部方法即时解密。

### D3 PostgreSQL 表结构与 Alembic `0002` 迁移

1. **`warehouse_datasources`**（主键 `code`）：
   - `code` (`TEXT`, PK)
   - `name` (`TEXT`, NOT NULL)
   - `engine` (`TEXT`, NOT NULL, `CHECK (engine IN ('doris', 'mysql'))`)
   - `host` (`TEXT`, NOT NULL)
   - `port` (`INTEGER`, NOT NULL, `CHECK (port BETWEEN 1 AND 65535)`)
   - `database_name` (`TEXT`, NOT NULL)
   - `username` (`TEXT`, NOT NULL)
   - `encrypted_password` (`TEXT`, NOT NULL)
   - `options` (`JSONB`, NOT NULL, `server_default=text("'{}'::jsonb")`)
   - `status` (`TEXT`, NOT NULL, `server_default=text("'active'")`, `CHECK (status IN ('active', 'disabled'))`)
   - `updated_by` (`TEXT`, NOT NULL)
   - `updated_at` (`TIMESTAMPTZ`, NOT NULL, `server_default=func.now()`)

2. **`warehouse_table_states`**（主键 `table_ref`，**故意不设外键**）：
   - `table_ref` (`TEXT`, PK)
   - `schema_fingerprint` (`TEXT`, NOT NULL)
   - `columns_snapshot` (`JSONB`, NOT NULL) — 数组元素结构：`{column_name, data_type, raw_type, is_nullable, is_key, db_comment}`
   - `key_model` (`TEXT`, NULL) — `'UNIQUE_KEY' | 'AGGREGATE_KEY' | 'DUPLICATE_KEY' | 'PRIMARY_KEY' | 'NONE'`
   - `suggested_grain` (`TEXT`, NULL)
   - `watermark_date` (`TEXT`, NULL)
   - `schema_synced_at` (`TIMESTAMPTZ`, NOT NULL, `server_default=func.now()`)
   - `watermark_checked_at` (`TIMESTAMPTZ`, NULL)

- 同步更新 `tests/conftest.py` 中 `pg_engine` fixture 的 `TRUNCATE` 语句，将 `warehouse_datasources, warehouse_table_states` 加入每用例前清理列表，避免测试间残留状态。

### D4 只读数仓连接器安全加固与元数据解析

- **异步卸载与并发护栏**：`PyMySQL` 为同步驱动，单次操作在 `async with self._semaphore:` 内通过 `asyncio.to_thread` 执行（默认并发上限 `3`，与 06 号文档 Doris 并发信号量一致）；每次调用短连接获取后在 `finally` 中确保关闭（避免线程池跨线程共享非线程安全连接）。
- **标识符防注入**：所有拼入 `SHOW CREATE TABLE` 或 `SELECT MAX(...)` 的库名、表名、列名、Doris `workload_group` 均经严格白名单校验（禁止空白、分号、反引号、引号、注释符），并用反引号包裹；`information_schema` 过滤条件全部走参数化绑定（`%s`）。
- **`DorisAdapter` 专属约束**：
  - 每次建连立刻执行 `SET query_timeout = <int>`（默认 `30`）、`SET exec_mem_limit = <int>`（默认 `2147483648`），若配置了 `workload_group` 再执行 `SET workload_group = '<ident>'`；
  - 严格锁定内部 Catalog `internal`：若传入非空 catalog 且不是 `internal`（如 `mysql_catalog`），或数据库名含 `.` 试图跨越外部联邦 Catalog（如 `mysql_catalog.orders`），直接抛 `ValueError` Fail-Closed 拒绝；
  - 解析 `SHOW CREATE TABLE` DDL 文本（纯函数可离线单测）：提取 `UNIQUE KEY(...)` / `AGGREGATE KEY(...)` / `DUPLICATE KEY(...)` 的键模型与有序键列；识别 `BITMAP` / `HLL` / `QUANTILE_STATE` / `ARRAY<...>` 覆盖 `information_schema.columns` 中可能被降级展示的类型；解析 `PARTITION BY RANGE(...)` / `PARTITION BY LIST(...)` / `AUTO PARTITION BY RANGE (date_trunc(...))` 提取物理分区列名（多分区列取首列日期/时间分区键）。
- **`MySQLAdapter` 专属约束**：
  - 每次建连立刻执行 `SET SESSION TRANSACTION READ ONLY` 与 `SET SESSION max_execution_time = <ms>`（默认 `15000`）；
  - 从 `information_schema.key_column_usage`（`CONSTRAINT_NAME = 'PRIMARY'`，按 `ORDINAL_POSITION` 排序）提取主键列；从 `information_schema.partitions` 读取 `PARTITION_EXPRESSION` 提取简单单列物理分区列名。

### D5 纯函数同步规划、人工区隔离与删列停用

- **选表边界**：`sync_tables` 在查询数仓前先校验：`tables` 非空、或 `prefixes` 非空、或 `all_tables=True` 至少满足其一，否则抛 `ValueError`。同数据源支持通过 `database` 参数覆盖默认 `database_name`（支持同实例跨库字典表，如 `doris_main:common_dim.country_info`），最终 `table_ref` 统一为二段式 `{datasource_code}:{database}.{table_name}`。
- **结构指纹**：`compute_schema_fingerprint(columns)` 将 `[(c.column_name.casefold(), c.data_type.casefold()) for c in columns]` 按 `column_name.casefold()` 排序后序列化计算 SHA-256（格式 `sha256:<hex>`），顺序稳定、与注释微调解耦（仅列名或物理类型变更才触发指纹变动）。
- **粒度草稿 `suggested_grain`**：
  - `UNIQUE_KEY` 且键列数 ≥ 2 → `"复合唯一键: col1, col2, ..."`；
  - `AGGREGATE_KEY` 且键列数 ≥ 2 → `"聚合维度键: col1, col2, ..."`；
  - `PRIMARY_KEY` 且键列数 ≥ 2 → `"复合主键: col1, col2, ..."`；
  - 单列非代理主键（如字典表唯一业务码）若列名为 `id` 则视为代理主键返回 `None`；`DUPLICATE_KEY` 允许重复行一律返回 `None`，留给人工按 Q8 补充大白话粒度说明。
- **初稿与保护规则**：
  - 新表初稿：`name = (table.comment or table.table_name)`，`category = "business" if table.partition_column else "dictionary"`，`partition_column = table.partition_column`，`grain = suggested_grain`。
  - 已有 `TableAsset`（含手工 `view_sql` 逻辑视图）：**永不修改内容、永不修改 `status`**。
  - 新列初稿：`name = (col.db_comment or col.column_name)`，`privacy = "normal"`。
  - 已有且仍存在于数仓的 `ColumnAsset`：**永不修改内容、永不修改 `status`**（保护人工中文口径，也避免复活人工停用的噪声列）。
  - 已从数仓消失且在编辑区为 `active` 的 `ColumnAsset`：归入 `columns_to_disable`，提交时单事务更新为 `status='disabled'`（保留原 `content` 中的人工中文备注，且自动触发既有 `lint_domain` / `publish` 阻断仍引用该列的指标）。
- **原子提交**：`dry_run=True` 只读不写库；`dry_run=False` 在单个 `async with self._engine.begin() as conn:` 事务内原子写入 `warehouse_table_states` 与 `semantic_assets`，失败全量回滚。

### D6 客观 `MAX(partition_column)` 水位线探测

- 仅对目标范围内启用且 `partition_column` 非空的 `TableAsset` 执行探测：
  - 物理表（`view_sql is None`）：调用对应数据源适配器执行 `SELECT MAX(\`{partition_column}\`) FROM \`{db}\`.\`{table}\``；
  - 逻辑视图（`view_sql is not None`）：先经 `parse_safe_query(table.view_sql)` 校验安全后执行 `SELECT MAX(\`{partition_column}\`) FROM ({view_sql}) AS _dp_wm`。
- 返回值格式化：`datetime` 取 `.date().isoformat()`，`date` 取 `.isoformat()`，`int`/`str` 去首尾空白转字符串（8 位纯数字如 `20261226` 保持原格式或按原值字符串保存），`None` 存 `None`。
- 落库仅执行 `warehouse_table_states` 的 `INSERT ... ON CONFLICT (table_ref) DO UPDATE SET watermark_date=..., watermark_checked_at=now()`（若该表尚未跑过结构同步，以空快照占位或仅更新水位线列），**全程零触碰 `semantic_assets`**。

### D7 极薄 CLI 凭据安全约定

- `generate-key` 独立执行，不需要 `--database-url` 与 `--actor`。
- `datasource-set` 支持 `--code`、`--name`、`--engine doris|mysql`、`--host`、`--port`、`--database`、`--username`、`--query-timeout`、`--exec-mem-limit`、`--workload-group`；密码仅允许 `--password-env <ENV_VAR>`、`--empty-password` 或未传时走 `getpass.getpass()`，绝不提供 `--password` 明文参数，规避 shell 历史与进程列表泄露。
- `datasource-list` 仅输出非敏感摘要；`sync` 与 `watermark` 复用既有 `--database-url` / `--actor` 解析规则与 Windows `WindowsSelectorEventLoopPolicy`。

## Risks / Trade-offs

- **4 处 `risk:red` 路径改动且总代码量预计接近 1,500–2,000 行** → 按 `tasks.md` 拆为 3 个逻辑清晰的批次依次提交验收，全部本地门禁全绿后拉起独立子 Agent 专审红区与边界。
- **Doris 不同小版本的 `SHOW CREATE TABLE` 格式差异**（如 `AUTO PARTITION BY RANGE (date_trunc(\`stat_date\`, 'day'))` 与传统 `PARTITION BY RANGE(\`stat_date\`)`）→ 解析器用正则同时覆盖 `RANGE(...)`、`LIST(...)` 与 `date_trunc(...)`，并在本机 `apache/doris:3.0.5` 容器上跑实库集成测试验证真实输出。
- **CI 云端环境无 Doris 容器** → 离线单测使用纯内存 fake `PyMySQL` 连接，100% 覆盖会话安全语句、DDL 解析、同步差异与水位线逻辑；真实 Doris 测试标记 `@pytest.mark.integration`，CI 离线门禁按既定规则 `-m "not eval and not integration"` 跳过，本机开发可随时一键实跑。
- **`tests/conftest.py` 清理范围若遗漏新表会污染跨用例状态** → Task 1.3 同步将 `warehouse_datasources` 与 `warehouse_table_states` 加入 `TRUNCATE` 语句。

## Migration Plan

- **升级**：运行 `uv sync --locked` 后执行 `alembic upgrade head`（应用 `0002` 迁移，新建 `warehouse_datasources` 与 `warehouse_table_states` 两张表，对已有 `semantic_assets` / `semantic_domain_releases` / `semantic_active_releases` 零改动、零锁表风险）；配置环境变量 `DATAPILOT_SECRET_KEYS`（可通过 `python -m datapilot.semantic generate-key` 生成）。
- **回退**：执行 `alembic downgrade 0001` 即可无损删除两张新表，既有 Spec 1 数据与快照 100% 不受影响。
