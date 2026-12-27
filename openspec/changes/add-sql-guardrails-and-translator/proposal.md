## Why

Spec 1–3 已打通语义资产治理、数仓元数据同步/漂移隔离与混合检索（关口 1），但 AI 生成的 SQL 尚缺乏发往数仓前的硬安全安检门与出库后的确定性前厅翻译包装。按 `docs/10-semantic-layer-design-draft-and-qa.md` §6 与 §7.2 的路线图，Spec 4 需要一次性落地「关口 2（执行前 5 道硬门禁与 RLS 改写）」与「关口 3（执行后脱敏打码、确定性中文翻译、绿/黄双标、水位线提醒与 0 行拼写建议）」，使系统在不盲信 AI 的前提下既守住权限/成本/防翻倍底线，又向前端与用户交付可直接消费的业务化结果。

## What Changes

- **扩展调用方行权限契约（向后兼容）**：在 `src/datapilot/semantic/retriever.py` 的 `AccessScope` 增补 `rls_filters`（按 `rls_dimension` 映射允许取值元组）与 `rls_bypass: bool = False`，不破坏已有调用方。
- **新增引擎无关 SQL AST 硬护栏（关口 2 前 4 闸）**：在 `src/datapilot/data/guardrails/` 新建严格引擎无关（零 `adapters` 导入、零 `doris`/`mysql` 分支）的 `sqlglot` AST 护栏，覆盖：
  1. **只读与语法闸**：单条只读 `SELECT`/`UNION`，禁 DDL/DML/多语句/可执行注释/优化器 Hint/危险函数/表值函数，禁止 `SELECT *` 与 `t.*`（仅放行 `COUNT(*)`）；
  2. **视野、列封锁、逻辑视图与 RLS 纯净子查询改写闸**：校验 `Not-in-View` 白名单与列级漂移阻断清单，拦截 `pii`/`confidential`/未授权列出现在 `SELECT`/`WHERE`/`GROUP BY`/`HAVING`/`ORDER BY` 任一子句；对配置了 `rls_dimension` 的表采用严格 Fail-Closed（缺权限且非 `rls_bypass` 直接拒绝），并将物理表与逻辑视图（`view_sql`）整节点替换为纯净安全内联子查询 `(SELECT <允许列> FROM ... WHERE <裸列RLS>) AS alias`；
  3. **顶层裸列分区裁剪闸**：对配置了 `partition_column` 的表强制顶层 `AND` 裸列过滤（禁对分区列套函数、禁 `OR` 穿透、禁仅写上界无下界），默认最大日期跨度 `366` 天（可配置），单边下界按表 `timezone` 计算至今日跨度；
  4. **三态可加性、指标路线与防翻倍/黄标探索连表闸**：拦截 `non_additive` 列/指标误用 `AVG()`/`SUM()` 与 `semi_additive` 沿日期 `SUM()`；校验单表指标选表属于 `routes[]` 且不混用多条路线；已登记安全边（`one_to_one`/`many_to_one` 且满足 `ON`/`extra_condition`）放行打绿标；`many_to_many`/`one_to_many` 及所有未登记边全面允许黄标探索，但由纯 AST 静态检查强制多行侧（未登记边要求两侧）先在 CTE/子查询按连接键预聚合到 `1:1` 后再连并打黄标。
- **扩展只读数仓适配器 `EXPLAIN` 物理成本预检（关口 2 第 5 闸，10% 引擎专属）**：在 `src/datapilot/data/adapters/` 为 `WarehouseAdapter` 新增 `check_cost()` 抽象方法与配置/结果模型——`DorisAdapter` 解析原生 `EXPLAIN` 拦截命中分区数超限（默认 `> 366`）及多行无条件 `VNESTED LOOP JOIN (CROSS JOIN)`（放行一侧明显为单行汇总/`LIMIT 1` 的占比组合）；`MySQLAdapter` 解析 `EXPLAIN FORMAT=JSON` 拦截 `access_type == "ALL"` 且预估扫描行数超限（默认 `> 100,000`，放行小字典表）。
- **新增出库脱敏与前厅确定性中文翻译器（关口 3）**：在 `src/datapilot/data/guardrails/` 实现：
  - `masked` 脱敏列原地打码（手机号/邮箱/短文本通用打码），原始明文绝不进入任何输出字段；
  - 正常列双轨输出：`rows` 保留脱敏后原始精确值供图表与计算，`display_rows` 输出数字枚举中文值与 `unit` 格式化文本供表格与 AI 阅读，附完整 `columns` 列说明书（官方指标 / AST 原列回溯 / 探索衍生列 + 单列绿/黄标）；
  - 松绑英文缩写硬拦截（`ROAS`/`CTR`/`CPI`/`LTV` 等探索衍生列直接放行并打黄标）；
  - 基于查询日期区间自动生成水位线/回溯稳定期提醒角标（`freshness_notices`），以及 0 行结果时的 `difflib` 编码词典拼写建议（`empty_result_suggestions`）。
- **新增端到端安全查询编排与本地 CLI 调试命令**：在 `src/datapilot/data/executor.py` 新增 `SafeQueryExecutor`（串联 `GuardrailContext` → AST 4 闸 → `adapter.check_cost()` → `adapter.fetch_rows()` → `ResultTranslator`，遇 `Unknown column` 等错误自动标注 `schema_drift_suspected`）；在 `python -m datapilot.semantic` 新增 `check-sql` 与 `run-sql` 调试子命令。
- **明确不在本次范围（Out of Scope）**：不可变 Zstd Parquet 落盘与瞬时 `:memory:` DuckDB 二次计算（后续 Layer 2 数据计算引擎）；AI 生成文本后的 0-Token `answer_numbers` 数字溯源（Layer 3 Agent 后置门禁）；0 行结果自动多步发 SQL 探针（Layer 3 Agent 工具循环策略）；Web 治理后台 API 与界面（Spec 5）。

## Capabilities

### New Capabilities
- `sql-guardrails-and-translator`: 执行前 5 道 SQL 安全硬护栏（90% 引擎无关 `sqlglot` AST 校验与 RLS/逻辑视图子查询改写 + 10% 数仓适配器 `EXPLAIN` 物理成本预检）、安全查询执行编排，以及执行后脱敏打码与前厅确定性中文翻译器（双轨输出、绿/黄双标、水位线/回溯期提醒与 0 行拼写建议）。

### Modified Capabilities
- `semantic-governance-tools`: 在 `python -m datapilot.semantic` 本地调试 CLI 新增 `check-sql`（离线 4 闸安检与改写预览）与 `run-sql`（全套 5 闸 + 实库执行 + 前厅中文翻译输出）两个只读调试子命令。

## Impact

- **受影响代码（含 `risk:red` 安全红区）**：
  - 新建 `src/datapilot/data/guardrails/`（`__init__.py`、`models.py`、`sql_guardrail.py`、`translator.py`）— `risk:red`，受 `tests/unit/test_architecture_boundaries.py` 强制约束（禁 `adapters` 导入与引擎判断分支）；
  - 扩展 `src/datapilot/data/adapters/`（`base.py`、`doris.py`、`mysql.py`）— `risk:red`；
  - 新建 `src/datapilot/data/executor.py`；
  - 轻量扩展 `src/datapilot/semantic/retriever.py`（`AccessScope`）与 `src/datapilot/semantic/cli.py`（`check-sql` / `run-sql`）。
- **数据库与第三方依赖**：零新增数据库表或 Alembic 迁移，零新增第三方 Python 依赖（复用已安装的 `sqlglot[c]>=30.41.0` 与标准库 `difflib`）。
- **验证与评审要求**：须全绿通过离线单元测试（含架构边界测试、安全红队/RLS 穿透/预聚合/双轨翻译/EXPLAIN 解析用例）、本地 Doris 实库集成测试与 `scripts/verify.py`，因触及 `risk:red` 路径须执行独立红区审查。
