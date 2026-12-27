# Tasks

> 分 3 批推进以控制单次人工审查体积：第 1 批为 PG 迁移 `0003` 与只读适配器扩展（触及 `risk:red` 的 `db/` 与 `data/adapters/`），第 2 批为纯函数探针与漂移追溯引擎，第 3 批为存储层集成、发布/回滚自动消解联动、CLI 扩展、本机 Doris 3.0.5 实库集成测试及独立红区审阅。

## 1. PG 迁移（0003）与只读适配器查询扩展

- [x] 1.1 在 `src/datapilot/db/tables.py` 新增无外键表 `semantic_drift_issues`（含 `ck_semantic_drift_issues_kind`/`status`、`uq_semantic_drift_issues_active` 局部唯一索引与 `ix_semantic_drift_issues_domain_status` 索引），编写 Alembic `0003` 迁移 `src/datapilot/db/migrations/versions/rev_0003_semantic_drift_issues.py`，更新 `tests/conftest.py` 的 `TRUNCATE` 列表覆盖 `semantic_drift_issues`；验证本地 PG 上 `alembic upgrade head`、`downgrade 0002`、`upgrade head` 往返无报错
- [x] 1.2 扩展 `src/datapilot/data/adapters/`（`base.py`、`doris.py`、`mysql.py`）：新增受控只读 `fetch_rows(sql, params=None, *, max_rows=20, ...)`（强制经 `validate_readonly_view_sql` 去注释重构与 `fetchmany(max_rows)` 截断）以及单条 `INFORMATION_SCHEMA.COLUMNS` 轻量批量列签名拉取 `fetch_table_column_signatures`；扩展 `tests/unit/test_warehouse_adapters.py` 覆盖 `fetch_rows` 安全拦截与截断、批量列签名拉取与外部联邦库阻断，验证 `uv run pytest tests/unit/test_warehouse_adapters.py tests/unit/test_architecture_boundaries.py` 与 `uv run mypy` 通过

## 2. 纯函数探针、类型兼容性矩阵与列级漂移追溯

- [x] 2.1 实现 `src/datapilot/semantic/probes.py`：
  - Join 键唯一性 / 重复样例 / 同源跨表条件 1 天分区 `LEFT JOIN` 扇出 SQL 组装与基数匹配判定（含 `one_to_one` 双侧校验与反向提示）；
  - 改动指标筛选 `select_changed_metrics` 与单表路由 1 天分区冒烟 SQL 组装（复合指标标 `skipped`）；
  - 物理类型大类与兼容性矩阵 `is_type_change_breaking`（跨大类与收窄标红，同大类安全扩容不误报）、数据库错误码识别 `is_schema_drift_db_error`（`1054`/`1146`）；
  - 基于 `ReleasePackage` 的列级 AST 漂移追溯 `find_drifted_release_assets`（覆盖单表指标、递归复合指标、关联边、编码字典与黄金 SQL，不株连同表健康指标）。
- [x] 2.2 编写 `tests/unit/test_semantic_probes.py` 全覆盖上述纯函数边界（重复键判定、`one_to_one` 左不唯一、跨表条件 SQL、改动指标过滤、类型兼容/不兼容矩阵、列级隔离不株连健康指标、多表 SQL 与黄金案例列名提取）；验证 `uv run pytest tests/unit/test_semantic_probes.py` 与 `uv run mypy` 通过

## 3. 存储集成、发布自动消解、CLI 扩展、本机 Doris 实库测试与红区审阅

- [x] 3.1 在 `src/datapilot/semantic/warehouse_store.py` 新增 `probe_join`、`smoke_preview_domain`、`patrol_schema_drift`、`recheck_table_on_error`、`list_drift_issues`，并在 `sync_tables(dry_run=False)` 删列/改类型时联动刷新线上漂移；在 `src/datapilot/semantic/store.py` 的 `publish()` 与 `rollback()` 事务内接入零循环依赖的漂移自动消解/恢复对账；编写 `tests/unit/test_semantic_drift_store.py`（本地真实 PG + 桩适配器）覆盖 Join 测通（普通/重复/跨表 1 天/`one_to_one`/跨源回退）、冒烟预览（仅测改动项/复合跳过/单条错误隔离）、三合一漂移检测（巡检/同步/1054 即时复核/局部唯一防重复/同大类扩容不误报）与恢复/重发自动 `resolved`；验证 `uv run pytest tests/unit/test_semantic_drift_store.py` 通过
- [x] 3.2 扩展 `src/datapilot/semantic/cli.py` 新增 `probe-join`（基数冲突返回非零退出码）、`smoke`、`drift-check`、`drift-list` 子命令；扩展 `tests/unit/test_semantic_cli.py` 覆盖新命令输出与退出码；验证 `uv run pytest tests/unit/test_semantic_cli.py` 与 `uv run mypy` 通过
- [x] 3.3 编写本机 Doris 3.0.5 实库集成测试 `tests/integration/test_doris_probes_and_drift.py`（标记 `@pytest.mark.integration`，未配置 `DATAPILOT_TEST_DORIS_HOST` 时跳过），用临时测试表（`finally` 清理，绝不改既有 4 张 `tianji_bi` 表）端到端验证真实 Join 唯一性与日期区间 1 天扇出测通、改动指标 1 天分区冒烟算真值、以及 `ALTER TABLE DROP COLUMN` + `patrol_schema_drift` / `recheck_table_on_error(1054)` 列级隔离与重发 `v2` 自动消解
- [x] 3.4 运行 `uv run python scripts/verify.py --base origin/dev`（离线门禁全绿）并在本机运行 `uv run pytest -m integration tests/integration/test_doris_probes_and_drift.py -v`；随后按 `AGENTS.md` 拉起独立 `risk:red` 子 Agent 专审 `db/`、`data/adapters/`、`probes.py`、`warehouse_store.py`、`store.py` 与 `cli.py` 的安全与业务边界并处理全部审查结论

## Workflow follow-up

- 人工审核代码通过并提交推送后，执行 `/opsx-archive` 归档本 change，同步生成 `openspec/specs/warehouse-probes-and-drift/spec.md` 与更新 `openspec/specs/semantic-governance-tools/spec.md`，至此 **Spec 2 全面收官**，准备进入 **Spec 3（混合检索与局部关联路网）**。
