# Proposal

## Why

语义层存储底座与离线治理工具（Spec 1：`semantic-asset-store`、`semantic-governance-tools`）已落地 8 种资产契约、不可变模块发布包、4 项静态体检、影响面查询与 YAML 导入导出，但目前表结构、字段清单与最新数据日期仍完全依赖人工手工录入或手写 YAML。随着接入表从几十张增长到未来数千张，手工维护物理表字段、复合主键粒度以及每日数据水位线成本极高。

本 change 落地 [10 号文档](../../../docs/10-semantic-layer-design-draft-and-qa.md) §7.2 中 **Spec 2 的前半部分（Spec 2-A）**：先打通只读数仓加密数据源管理、安全只读 Doris / MySQL 连接器、带差异预览的表列元数据自动同步（机器探查区与人工编辑区严格隔离），以及客观 `MAX(分区列)` 最新数据日期（水位线）探测，为后续 Spec 2-B（Join 唯一性实测、发布前 1 天冒烟试算、三合一改表漂移与列级 `incompatible` 隔离）奠定稳定底座，同时控制单次变更体积便于逐行人工审阅。

## What Changes

- **数据源密码加密基座与主密钥轮换**：在 `src/datapilot/core/security.py` 基于 `cryptography.fernet.MultiFernet` 实现数据源密码加解密与密钥轮换；主密钥仅从环境变量 `DATAPILOT_SECRET_KEYS` 读取（支持逗号分隔多把密钥），严禁内置默认密钥，未配置或格式非法时 Fail-Closed 报错。
- **两张独立机器侧 PostgreSQL 表（Alembic `0002` 迁移，不改动现有 3 张语义表）**：
  - `warehouse_datasources`：存储只读数仓数据源连接信息与加密密文密码（`encrypted_password`），含引擎专属安全限制参数 `options`（JSONB）与启停状态。
  - `warehouse_table_states`（无外键）：独立存储机器从数仓实测回来的表结构指纹（`schema_fingerprint`）、物理列快照（`columns_snapshot`）、键模型（`key_model`）、自动提取的复合主键粒度草稿（`suggested_grain`）与最新数据日期（`watermark_date`），避免日常水位线刷新与表巡检污染 `semantic_assets` 的人工审计时间或与 YAML 备份冲突。
- **可插拔只读 Doris / MySQL 连接器（`WarehouseAdapter`）**：在 `src/datapilot/data/adapters/` 基于 `PyMySQL`（受控线程池卸载 + 并发信号量限流）实现 `DorisAdapter` 与 `MySQLAdapter`。建连自动施加只读、查询超时、内存上限与 Doris `workload_group` 限制；`DorisAdapter` 锁死内部库 `internal`，Fail-Closed 拦截 `mysql_catalog.*` 等外部联邦库穿透；支持元数据读取与 Doris `SHOW CREATE TABLE` 解析（`UNIQUE KEY` / `AGGREGATE KEY` / `DUPLICATE KEY`、`BITMAP`/`HLL` 等特殊类型及物理分区列）。
- **先预览后落库的表列元数据同步**：要求显式指定表名列表或表名前缀过滤（仅显式指定 `all_tables=True` 才扫全库，防误扫 `tmp_`/`bak_` 临时表）；支持 `dry_run=True` 零写入差异预览与 `dry_run=False` 单事务原子落库。首次发现新表/新列时自动生成 `TableAsset`（有物理分区自动填 `partition_column` 并标 `business`，无分区标 `dictionary`，复合主键自动填 `grain`）与 `ColumnAsset` 初稿；后续重同步绝不覆盖人工编辑内容与人工停用状态；若物理列已从数仓消失，则在编辑区自动标为 `status='disabled'`（绝不物理删除，保留人工备注并让现有发布前静态体检自动红牌拦住仍引用死列的指标）。
- **客观最新数据日期（水位线）探测**：对已配置 `partition_column` 的物理表与经安全校验的逻辑视图执行轻量 `SELECT MAX(<partition_column>)`（不设拍脑袋的行数百分比魔法阈值），仅更新 `warehouse_table_states` 的 `watermark_date` 与 `watermark_checked_at`，零改动 `semantic_assets`。
- **极薄本地 CLI 扩展**：在 `python -m datapilot.semantic` 新增 `generate-key`、`datasource-set`（仅通过 `--password-env` / `--empty-password` / 交互式 `getpass` 读密，不提供明文 `--password` 参数）、`datasource-list`、`datasource-disable`、`datasource-enable`、`sync [--dry-run]`、`watermark`。

**不在本 change 内**（留给后续 change）：
- **Spec 2-B**：实库 `JOIN` 右表键唯一性探针、发布前新增/改动指标 1 天分区实库冒烟预览、三合一结构漂移监测与针对已发布快照的列级 `incompatible` 阻断；
- **Spec 3**：`content_hash` 与 `halfvec` 向量刷新、进程内 BM25 混合检索与局部关联路网；
- **Spec 4**：SQL 执行前 `sqlglot` AST 五道护栏与结果翻译器；
- **Spec 5**：治理后台 REST API 与前端向导界面。

## Capabilities

### New Capabilities
- `warehouse-metadata-sync`: 加密只读数仓数据源管理、Doris / MySQL 安全只读连接器、先预览后落库的表列元数据同步（机器区与人工区隔离）以及客观 `MAX(partition_column)` 最新数据日期探测。

### Modified Capabilities
- `semantic-governance-tools`: 扩展 `python -m datapilot.semantic` 极薄本地 CLI，新增主密钥生成、数据源启停管理、带 `--dry-run` 的表结构同步与水位线刷新子命令。

## Impact

- **代码（含 4 处 `risk:red` 路径）**：
  - `src/datapilot/core/errors.py`（新增 `ConfigurationError`）、`src/datapilot/core/security.py`（`risk:red`，`MultiFernet` 加密基座）；
  - `src/datapilot/db/tables.py` 与 `src/datapilot/db/migrations/versions/rev_0002_warehouse_sync_and_watermark.py`（`risk:red`，新增 `warehouse_datasources` 与 `warehouse_table_states`）；
  - `src/datapilot/data/adapters/`（`risk:red`，新增 `base.py`、`doris.py`、`mysql.py`、`__init__.py`）；
  - `src/datapilot/semantic/sync.py`（纯函数指纹、粒度草稿与差异规划）、`src/datapilot/semantic/warehouse_store.py`（独立 `WarehouseSyncStore` 仓储：数据源 CRUD、单事务原子同步与水位线刷新）、`src/datapilot/semantic/cli.py`（新增子命令）。
- **测试**：更新 `tests/conftest.py` 的表清理列表；新增离线单测 `tests/unit/test_core_security.py`、`tests/unit/test_warehouse_adapters.py`、`tests/unit/test_semantic_sync.py`、`tests/unit/test_semantic_store_sync.py` 与扩展 `tests/unit/test_semantic_cli.py`；新增本机 Doris 容器实库集成测试 `tests/integration/test_doris_sync_watermark.py`（标记 `@pytest.mark.integration`，CI 离线门禁自动跳过）。
- **依赖**：`pyproject.toml`（`risk:red`）与 `uv.lock` 新增运行时依赖 `cryptography`、`pymysql`，开发依赖新增 `types-PyMySQL`。
- **文档**：[docs/10-semantic-layer-design-draft-and-qa.md](../../../docs/10-semantic-layer-design-draft-and-qa.md) 增补 Q32、Q33 记录本轮架构取舍。
