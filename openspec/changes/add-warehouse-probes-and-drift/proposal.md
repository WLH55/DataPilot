# Proposal

## Why

Spec 2-A（`add-warehouse-sync-and-watermark`）已打通加密只读数据源管理、Doris/MySQL 安全连接器、带预览的表列自动同步与客观 `MAX(分区列)` 最新数据日期探测。但语义层在上线运行前后仍缺最后三道与真实数仓联动的防线：
1. 管理员登记表间关联边（`JoinAsset`）时，无法一键实库验证连接键会不会把左表指标翻倍（如配错主键或配置表日期区间重叠）；
2. 发布模块前，4 项静态体检只查语法与引用，查不出“把微美元换算 `/ 1000000` 手滑写成 `/ 10000`”这类数值量级事故；
3. 线上快照 `v1` 生效后，若数仓 DBA 突然删列或把数值列改成字符串，系统缺少定时巡检与线上报错（`Unknown column` / `Table doesn't exist`）即时复核机制，也无法在不篡改只读快照、不株连同表健康指标的前提下精准拉闸阻断受损资产。

本 change 落地 [10 号文档](../../../docs/10-semantic-layer-design-draft-and-qa.md) §7.2 中 **Spec 2 的后半部分（Spec 2-B）**，补齐实库探针与三合一结构漂移守护，正式收官整个 Spec 2。

## What Changes

- **实库 `JOIN` 键唯一性与防翻倍探针**：在 `WarehouseSyncStore` 提供 `probe_join(...)`，根据有向关联边（`left -> right`）与条件形态精准测通：
  - 普通无条件或仅过滤右表的边（`many_to_one`）：仅查右表 `COUNT(*)` vs `COUNT(DISTINCT 右键)` 及最多 5 个重复键样例（极快、零左表扫描）；若声明 `one_to_one` 则同时验证左右两表唯一性；
  - 同源且带跨表 `extra_condition`（如日期区间 `l.stat_date BETWEEN r.start_date AND r.end_date`）的边：取左表最新 1 天分区对比 `LEFT JOIN` 前后左表行数是否放大（`joined_rows > left_rows`）；
  - 跨源带跨表条件的边退回测右表并提示跨源走 DuckDB 预聚合；核对实测结果与 `join.cardinality` 是否一致，不匹配时明确告警（含方向可能填反提示）。
- **发布前改动指标 1 天分区实库冒烟预览**：提供独立的 `smoke_preview_domain(domain_code)`（不硬绑死在 `publish()` 事务内，避免数仓维护窗口或离线单测卡死发布）。自动对比编辑区待发布指标与当前线上 `active_release`，仅针对新增或公式/过滤/路由有改动的单表指标路由，取最新 1 天分区（复用 `watermark_date` 或即时查 `MAX(分区列)`，无分区小表直接试算）跑出真实数值与命中行数供发布人扫一眼确认；跨表/跨源复合指标标为 `skipped` 并提示人工核验参考 SQL。
- **三合一改表结构漂移监测与列级 `incompatible` 精准隔离**：
  - 新增 1 张无外键表 **`semantic_drift_issues`**（Alembic `0003` 迁移，不改动既有 5 张表），记录 `incompatible` / `resolved` 漂移状态与大白话原因，并在 `WHERE status = 'incompatible'` 上建局部唯一索引防巡检重复插行；
  - 统一驱动三种入口：① 定时批量轻量指纹巡检（仅查 `INFORMATION_SCHEMA.COLUMNS`，零业务行扫描）；② 手动同步联动；③ 线上 SQL 撞到原生 `Unknown column`（`1054`）或 `Table doesn't exist`（`1146`）时的即时单表复核（禁止 AI 瞎猜替补列）；
  - 精准标红口径：删表、删列与跨大类改类型（如数字改字符串、日期改数字、标量改数组/位图）标红 `incompatible`；同大类安全扩容（如 `varchar(50) → varchar(255)`、`int → bigint`、`decimal(18,2) → decimal(22,6)`）只刷指纹不误报；
  - 针对各模块当前线上生效快照 `active_release` 做列级 AST 依赖追溯（覆盖单表指标、复合指标、关联边、编码字典与黄金 SQL），仅阻断真正依赖变更列的资产，同表其他健康指标照常可查；
  - 自动消解：下次巡检/同步发现物理列恢复兼容，或管理员修正口径重新发布新版本（或切换版本）后不再依赖漂移列时，自动将对应告警标为 `resolved`。
- **极薄本地 CLI 扩展**：在 `python -m datapilot.semantic` 新增 `probe-join`、`smoke`、`drift-check`、`drift-list` 子命令。

**不在本 change 内**（留给后续 change）：
- **Spec 3**：`content_hash` 与 `halfvec` 向量刷新、进程内 BM25 混合检索与局部关联路网；
- **Spec 4**：SQL 执行前 `sqlglot` AST 五道护栏（消费 `semantic_drift_issues` 做在线查询硬拦截）与前厅翻译器；
- **Spec 5**：治理后台 REST API 与前端向导界面（展示冒烟预览卡片与漂移标红状态）；
- **Phase 1 明确砍掉**：动态实体名全量搬运抽样、定时跨层数值对账（DWS vs DWD）。

## Capabilities

### New Capabilities
- `warehouse-probes-and-drift`: 实库 `JOIN` 键唯一性与防翻倍探针、发布前改动指标 1 天分区冒烟预览、三合一改表结构漂移监测（定时巡检 / 手动同步联动 / 在线错误即时复核）与无外键列级 `incompatible` 追踪及自动消解。

### Modified Capabilities
- `semantic-governance-tools`: 扩展 `python -m datapilot.semantic` 极薄本地 CLI，新增 `probe-join`、`smoke`、`drift-check`、`drift-list` 子命令。

## Impact

- **代码（含 2 处 `risk:red` 路径）**：
  - `src/datapilot/db/tables.py` 与 `src/datapilot/db/migrations/versions/rev_0003_semantic_drift_issues.py`（`risk:red`，新增无外键表 `semantic_drift_issues`）；
  - `src/datapilot/data/adapters/base.py`、`doris.py`、`mysql.py`（`risk:red`，新增受控只读 `fetch_rows` 与批量轻量 `INFORMATION_SCHEMA` 列签名巡检）；
  - `src/datapilot/semantic/probes.py`（纯函数：Join 探针 SQL 组装与判定、改动指标 diff 与冒烟 SQL 组装、类型兼容性矩阵、针对 `ReleasePackage` 的列级漂移受影响资产计算）；
  - `src/datapilot/semantic/warehouse_store.py`（新增 `probe_join`、`smoke_preview_domain`、`patrol_schema_drift`、`recheck_table_on_error`、`list_drift_issues`、`reconcile_domain_drift`）；
  - `src/datapilot/semantic/store.py`（`publish()` / `rollback()` 切完生效指针后自动调用漂移消解，或同事务内清理不再受影响的旧漂移记录）；
  - `src/datapilot/semantic/cli.py`（新增 4 个子命令）。
- **测试**：更新 `tests/conftest.py` 的 `TRUNCATE` 列表覆盖 `semantic_drift_issues`；新增离线单测 `tests/unit/test_semantic_probes.py`、`tests/unit/test_semantic_drift_store.py`、扩展 `tests/unit/test_warehouse_adapters.py` 与 `tests/unit/test_semantic_cli.py`；新增本机 Doris 3.0.5 实库集成测试 `tests/integration/test_doris_probes_and_drift.py`（标记 `@pytest.mark.integration`）。
- **依赖**：无新增第三方依赖（100% 复用既有 `pymysql`、`sqlglot`、`sqlalchemy`）。
- **文档**：[docs/10-semantic-layer-design-draft-and-qa.md](../../../docs/10-semantic-layer-design-draft-and-qa.md) 增补 Q34、Q35。
