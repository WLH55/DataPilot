## 1. Access Scope & Guardrail Core Contracts

- [x] 1.1 在 `src/datapilot/semantic/retriever.py` 中向后兼容扩展 `AccessScope`（增补 `rls_filters: Mapping[str, tuple[str, ...]]` 与 `rls_bypass: bool = False`，并确保不破坏现有检索单测与调用方）。
- [x] 1.2 新建 `src/datapilot/data/guardrails/models.py` 与 `__init__.py`（严格零 `adapters` 导入、零引擎字面量分支），定义 `GuardrailConfig`、`GuardrailContext`（支持从一次或多次 `RetrievalResult` / `TableExpandResult` 增量构建与合并）、`GuardrailViolation`、`QueryDateRange`、`ColumnLineage`、`GuardrailDecision`、`ColumnDisplayMeta`、`FreshnessNotice`、`EmptyResultSuggestion` 与 `GuardedQueryResult`。

## 2. Gate 2 — Engine-Agnostic `sqlglot` AST Hard Guardrails & RLS Rewriter

- [x] 2.1 在 `src/datapilot/data/guardrails/sql_guardrail.py` 实现第 1 闸（只读单语句 `SELECT`/`UNION`、禁写操作/可执行注释/Hint/危险函数/表值函数/外部 Catalog、禁 `SELECT *` 与 `t.*` 保留 `COUNT(*)`）与第 2 闸前置检查（作用域解析、表名→`table_ref` 消歧映射、`Not-in-View` 与漂移阻断拦截、全子句 `pii`/`confidential`/`masked`/未授权列封锁，以及输出列血缘与 `is_masked` 传播追踪）。
- [x] 2.2 在 `src/datapilot/data/guardrails/sql_guardrail.py` 实现第 3 闸（配置了 `partition_column` 的表强制顶层 `AND` 裸列过滤、禁套函数/禁 `OR`/禁单上界、默认 `366` 天可配置最大跨度、单边下界按表 `timezone` 计算至今日跨度，并采集每表 `QueryDateRange`）。
- [x] 2.3 在 `src/datapilot/data/guardrails/sql_guardrail.py` 实现第 4 闸（三态可加性拦截 `non_additive` `AVG`/`SUM` 与 `semi_additive` 跨天 `SUM`；单表指标 `routes[]` 归属与禁混用多路线；已登记安全边绿标放行、多行/未登记边全面黄标探索并做纯 AST 静态 `1:1` 预聚合校验；区分多行无条件笛卡尔积拦截与单行占比 `CROSS JOIN` 放行）。
- [x] 2.4 在 `src/datapilot/data/guardrails/sql_guardrail.py` 实现校验通过后的纯净安全子查询改写（严格 Fail-Closed RLS 校验，将每处物理表或经只读校验的逻辑视图 `view_sql` 整节点替换为 `(SELECT <允许列> FROM ... [WHERE <裸列RLS>]) AS <alias>`，免疫 `OR 1=1`/CTE/`UNION ALL`/`LEFT JOIN` 绕过）。

## 3. Gate 2.5 — Pluggable Warehouse Adapter `EXPLAIN` Cost Pre-Check

- [x] 3.1 在 `src/datapilot/data/adapters/base.py` 新增 `CostCheckConfig`（默认 `max_partitions=366`、`max_mysql_full_scan_rows=100_000`）、`CostCheckResult` 与抽象方法 `WarehouseAdapter.check_cost()`。
- [x] 3.2 在 `src/datapilot/data/adapters/doris.py` 实现 `DorisAdapter.check_cost()`：执行 `EXPLAIN`，解析 `VOlapScanNode` 的 `partitions=hit/total` 拦截超限分区，拦截多行无条件 `VNESTED LOOP JOIN (CROSS JOIN)` 并放行单行汇总占比组合。
- [x] 3.3 在 `src/datapilot/data/adapters/mysql.py` 实现 `MySQLAdapter.check_cost()`：执行 `EXPLAIN FORMAT=JSON`，递归遍历表扫描节点拦截 `access_type == "ALL"` 且预估扫描行数超限的大表全表扫，放行小字典表。

## 4. Gate 3 — Post-Execution Masking & Front-of-House Chinese Translator

- [x] 4.1 在 `src/datapilot/data/guardrails/translator.py` 实现通用脱敏打码函数（手机号/邮箱/短文本）并按 `ColumnLineage.is_masked` 对输出列原地抹除明文，确保 `rows` 与 `display_rows` 零明文泄漏。
- [x] 4.2 在 `src/datapilot/data/guardrails/translator.py` 实现双轨结果输出与前厅确定性中文翻译器：三层 `ColumnDisplayMeta`（官方指标代号 → AST 原物理列回溯 → 探索衍生列，松绑 `ROAS`/`CTR`/`CPI`/`LTV` 等英文缩写）、极简编码字典中文翻译、`unit` 格式化、全局绿/黄双标汇总、水位线/回溯稳定期 `freshness_notices`，以及 0 行结果 `difflib` 编码拼写建议 `empty_result_suggestions`。

## 5. End-to-End Safe Executor & Local Debug CLI

- [x] 5.1 新建 `src/datapilot/data/executor.py` 实现 `SafeQueryExecutor`，按序串联 AST 4 闸 → `adapter.check_cost()` → `adapter.fetch_rows()` → `ResultTranslator`，护栏拦截时零数仓调用，实库执行遇 `Unknown column`/`Table doesn't exist` 时标注 `schema_drift_suspected=True` 与受影响表清单。
- [x] 5.2 在 `src/datapilot/semantic/cli.py` 新增 `check-sql`（离线 4 闸安检、改写 SQL 与绿/黄标预览）与 `run-sql`（全套 5 闸 + 实库执行 + 前厅双轨翻译与提醒输出）调试子命令，拦截或异常时返回非零退出码。

## 6. Verification, Red-Team Regression Tests & Red-Tier Review

- [x] 6.1 编写离线单元测试 `tests/unit/test_sql_guardrails.py` 与 `tests/unit/test_result_translator.py`，全面覆盖只读/星号、视野/漂移拦截、PII 侧信道、`OR 1=1`/CTE/`UNION ALL`/`LEFT JOIN` RLS 穿透、逻辑视图展开、分区裁剪与 366 天跨度、三态可加性、`routes[]`、已登记边与黄标预聚合、Doris/MySQL `EXPLAIN` 解析、血缘脱敏防绕过、双轨翻译与英文缩写放行、水位线角标、0 行拼写建议、以及 `SafeQueryExecutor` 和 CLI `check-sql`/`run-sql`。
- [x] 6.2 编写实库集成测试 `tests/integration/test_guardrails_live_doris.py`（`@pytest.mark.integration`），针对本地 Doris `tianji_bi` 真实表跑通 `DorisAdapter.check_cost()` + `SafeQueryExecutor` 全链路。
- [x] 6.3 运行 `uv run python scripts/verify.py` 确保 `ruff`、`mypy`、`test_architecture_boundaries.py` 与全部离线测试 100% 通过；因触及 `risk:red` 安全目录，启动独立红区子 Agent 专项审查业务语义与安全绕过边界并修复所有高/中危问题后再回归全绿。
