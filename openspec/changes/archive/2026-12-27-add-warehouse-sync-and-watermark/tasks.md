# Tasks

> 分 3 批推进以控制单次人工审查体积：第 1 批（依赖、加密底座、PG 迁移 `0002`）与第 2 批（只读数仓连接器、纯函数同步规划）触及 `.github/risk-rules.json` 的 `risk:red` 路径，第 3 批完成存储集成、CLI 扩展、本机 Doris 实库集成测试及独立红区评审。

## 1. 依赖、加密底座与 PG 迁移（0002）

- [x] 1.1 在 `pyproject.toml` 新增运行时依赖 `cryptography`、`pymysql`，在 dev 依赖组新增 `types-PyMySQL` 并更新 `uv.lock`；验证 `uv sync --locked` 与 `uv run python -c "import cryptography, pymysql"` 成功
- [x] 1.2 在 `src/datapilot/core/errors.py` 增补 `ConfigurationError(DataPilotError)`，并实现 `src/datapilot/core/security.py`（`generate_fernet_key`、`PasswordCipher` 基于 `MultiFernet` 读取 `DATAPILOT_SECRET_KEYS` 支持密钥轮换、Fail-Closed 与零密钥泄露报错）；编写 `tests/unit/test_core_security.py` 并验证 `uv run pytest tests/unit/test_core_security.py tests/unit/test_architecture_boundaries.py` 与 `uv run mypy` 通过
- [x] 1.3 在 `src/datapilot/db/tables.py` 定义 `warehouse_datasources` 与 `warehouse_table_states`（无外键），编写 Alembic `0002` 迁移 `src/datapilot/db/migrations/versions/rev_0002_warehouse_sync_and_watermark.py`，更新 `tests/conftest.py` 的 `TRUNCATE` 列表覆盖两张新表；验证本地 PG 上 `alembic upgrade head`、`downgrade 0001`、`upgrade head` 往返无报错

## 2. 只读数仓连接器与纯函数同步规划

- [x] 2.1 实现 `src/datapilot/data/adapters/`（`base.py`、`doris.py`、`mysql.py`、`__init__.py`）：统一 `WarehouseAdapter` 抽象、`PyMySQL` 线程池卸载 + 并发信号量、`DorisAdapter`（`query_timeout`/`exec_mem_limit`/`workload_group` + `internal` Catalog 硬锁拦截外部联邦库 + `SHOW CREATE TABLE` 解析键模型/特殊类型/分区列）、`MySQLAdapter`（`TRANSACTION READ ONLY`/`max_execution_time` + 主键/分区元数据）与 `MAX(partition_column)` 水位线查询；编写 `tests/unit/test_warehouse_adapters.py` 离线全覆盖并验证 `uv run pytest tests/unit/test_warehouse_adapters.py tests/unit/test_architecture_boundaries.py` 与 `uv run mypy` 通过
- [x] 2.2 实现 `src/datapilot/semantic/sync.py`（纯函数：结构指纹计算、复合主键粒度草稿生成、显式选表过滤校验、`plan_table_sync` 同步差异规划含新表/新列初稿、人工编辑与人工停用保留、消失物理列标 `disabled`，以及水位线结果格式化）；编写 `tests/unit/test_semantic_sync.py` 并验证 `uv run pytest tests/unit/test_semantic_sync.py` 与 `uv run mypy` 通过

## 3. PG 存储集成、CLI 扩展、本机 Doris 实库测试与红区评审

- [x] 3.1 新增独立仓储 `src/datapilot/semantic/warehouse_store.py`（`WarehouseSyncStore`）：实现加密数据源 CRUD（`upsert_datasource`、`get_datasource`、`list_datasources`、`disable_datasource`、`enable_datasource`，只读对象绝不暴露密码）、`get_table_state`/`list_table_states`、单事务原子 `sync_tables(dry_run=...)` 与零污染 `refresh_watermarks(...)`；编写 `tests/unit/test_semantic_store_sync.py`（真实本地 PG + 桩适配器）覆盖干跑零写入、事务回滚、重同步不覆写人工口径/不复活人工停用列、删列自动停用并触发 `publish` 红牌拦截、以及水位线刷新不改动 `semantic_assets.updated_at`；验证 `uv run pytest tests/unit/test_semantic_store_sync.py` 通过
- [x] 3.2 扩展 `src/datapilot/semantic/cli.py`：新增 `generate-key`、`datasource-set`（仅 `--password-env`/`--empty-password`/`getpass` 读密）、`datasource-list`、`datasource-disable`、`datasource-enable`、`sync [--dry-run]`、`watermark` 子命令；扩展 `tests/unit/test_semantic_cli.py` 覆盖新命令参数校验、凭据隐藏、未传选表过滤条件非零退出码与干跑预览；验证 `uv run pytest tests/unit/test_semantic_cli.py` 与 `uv run mypy` 通过
- [x] 3.3 编写本机 Doris 实库集成测试 `tests/integration/test_doris_sync_watermark.py`（标记 `@pytest.mark.integration`，未配置 `DATAPILOT_TEST_DORIS_HOST` 时安全跳过），对接本机 `datapilot-test-doris`（`127.0.0.1:19030`）验证真实 `UNIQUE KEY` + `PARTITION BY RANGE(stat_date)` + `BITMAP` 表的首次同步、`ALTER TABLE ADD/DROP COLUMN` 重同步与 `MAX(stat_date)` 水位线探测
- [x] 3.4 运行 `uv run python scripts/verify.py --base origin/dev`（离线质量门禁全绿）并在本机运行 `uv run pytest -m integration tests/integration/test_doris_sync_watermark.py`；随后按 `AGENTS.md` 拉起独立 `risk:red` 子 Agent 专审 `core/security.py`、`db/`、`data/adapters/` 与 `pyproject.toml` 的安全与业务边界并处理审查结论

## Workflow follow-up

- 人工审核通过并提交推送后，执行 `/opsx-archive` 归档本 change，同步生成 `openspec/specs/warehouse-metadata-sync/spec.md` 与更新 `openspec/specs/semantic-governance-tools/spec.md`，随后开启 **Spec 2-B**（Join 唯一性实测、发布 1 天冒烟与三合一改表漂移隔离）。
