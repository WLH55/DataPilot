# Tasks

> 分两批提交以控制单次审查体积：第 1 组为依赖与纯离线模块（因 1.1 修改 `pyproject.toml`，按 `.github/risk-rules.json` 会触发 `risk:red`），第 2 组为 PostgreSQL 存储集成、极薄 CLI 与回归验证。

## 1. 依赖与纯离线治理模块

- [x] 1.1 在 `pyproject.toml` 新增运行时依赖 `sqlglot`（优先试装 `sqlglot[c]`，若 Windows Python 3.12 无预编译 wheel 则回退纯 Python `sqlglot`）与 `pyyaml`，在 dev 依赖组新增 `types-PyYAML` 并更新 `uv.lock`；验证 `uv sync --locked` 与 `uv run python -c "import sqlglot, yaml"` 成功
- [x] 1.2 在 `src/datapilot/semantic/errors.py` 增补 `YamlImportError(DataPilotError)`，并实现 `src/datapilot/semantic/linter.py`（4 项静态体检纯函数 + 复用型 `sqlglot` 安全解析与表/列引用提取助手）；编写 `tests/unit/test_semantic_linter.py` 覆盖严格列引用缺失、路由/规则/依赖越界、复合指标循环依赖、同义词归一化撞车与空白同义词、SQL 语法/多语句/写操作/危险函数拦截、同表上下文隐私列红线、缺 `unit`/缺 `partition_column` 黄牌不阻断；验证 `uv run pytest tests/unit/test_semantic_linter.py` 与 `uv run mypy` 通过
- [x] 1.3 实现 `src/datapilot/semantic/impact.py`（纯函数影响面分析，覆盖 `table` / `column` / `metric`、区分直接与传递依赖、BFS 防环遍历、黄金案例 SQL 表名 AST 匹配）；编写 `tests/unit/test_semantic_impact.py` 覆盖三类目标、递归复合指标、有环防死循环、目标缺失报错与跨表同名列隔离；验证 `uv run pytest tests/unit/test_semantic_impact.py` 与 `uv run mypy` 通过
- [x] 1.4 实现 `src/datapilot/semantic/yaml_io.py`（`safe_load` 单文件/目录按字典序加载、8 分段严格校验、批内重复身份证拦截、可选 `status` 剥离与差异计划 `plan_yaml_import`、确定性中文导出 `dump_domain_yaml`）；编写 `tests/unit/test_semantic_yaml.py` 覆盖未知顶层段名、批内重复身份证、增量不碰文件外资产、未写 `status` 不复活并产出 `disabled_warnings`、显式 `status` 切换、无变化跳过及导出再导入 0 变更往返；验证 `uv run pytest tests/unit/test_semantic_yaml.py` 与 `uv run mypy` 通过

## 2. PG 存储集成、极薄 CLI 与回归验证

- [x] 2.1 更新 `src/datapilot/semantic/store.py`：新增 `lint_domain()`、`analyze_impact()`、`import_yaml(dry_run=...)`（单事务原子提交、无变化不刷新审计时间）、`export_domain_yaml()`，并在 `publish()` 的 `REPEATABLE READ` 事务内接入静态体检红牌拦截（黄牌放行）；更新 `tests/unit/test_semantic_store.py` 现有 `_seed_realtime_module` 补齐被引用的 4 个 `ColumnAsset`（`stat_date`、`asset_type`、`project_id`、`id`），并新增回归用例覆盖红牌拦发布、黄牌放行、影响面查询、YAML 干跑预览/单事务回滚/显式启停/导出再导入零变更往返；验证本地 PG 下 `uv run pytest tests/unit/test_semantic_store.py` 通过
- [x] 2.2 实现 `src/datapilot/semantic/cli.py` 与 `src/datapilot/semantic/__main__.py`（标准库 `argparse`，支持 `import [--dry-run]`、`export`、`lint`、`impact`、`publish`、`rollback`，Windows 配置 `WindowsSelectorEventLoopPolicy`，红牌或异常返回非零退出码）；编写 `tests/unit/test_semantic_cli.py` 覆盖参数解析、`lint` 红牌非零退出码、`import --dry-run` 零副作用与导出/查询路径；验证 `uv run pytest tests/unit/test_semantic_cli.py` 与 `uv run mypy` 通过
- [x] 2.3 运行 `uv run python scripts/verify.py --base origin/dev`（或等价 `ruff check .`、`ruff format --check .`、`mypy`、`pytest -m "not eval and not integration" --cov`）全绿；因触及 `risk:red`（`pyproject.toml`），按 `AGENTS.md` 拉起独立子 Agent 审阅红区与业务语义边界并处理结论

## Workflow follow-up

- 人工审核通过后执行 `/opsx-archive` 归档本 change，并确认 `openspec/specs/semantic-governance-tools/spec.md` 已生成、`openspec/specs/semantic-asset-store/spec.md` 已同步。
