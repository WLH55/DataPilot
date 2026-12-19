# Tasks

> **蜂群并行施工提示**：完成第 1 节前置依赖锁定后，**第 2 节（Track A：`data/guardrails/`）**、**第 3 节（Track B：`data/adapters/`）** 与 **第 4 节（Track C：`storage.py` / `duckdb_engine.py` / `post_gates.py`）** 拥有严格不重叠的文件所有权，可由 3 个并发 Worker 并行实施；三轨验收后汇总执行第 5 节与第 6 节。

## 1. 依赖锁定与架构边界门禁升级（前置单轨）

- [x] 1.1 在 `pyproject.toml` 的 `[project].dependencies` 中声明 `sqlglot[c]>=26.0.0`、`PyMySQL>=1.1.1`、`pyarrow>=19.0.0`、`duckdb>=1.2.0`，在 `[dependency-groups].dev` 中补充 `pytest-asyncio>=0.25.0` 与 `types-PyMySQL>=1.1.0`（如 `pyarrow` 缺少完整存根则仅在 `[[tool.mypy.overrides]]` 为 `pyarrow.*` 精准配置，不放宽仓库严格类型规则），执行 `uv lock` 与 `uv sync --locked` 验证全部依赖离线可导入
- [x] 1.2 升级 `tests/unit/test_architecture_boundaries.py`，在已有导入隔离检查基础上，新增针对 `src/datapilot/data/guardrails/` 源码的 AST 静态红线检查，拦截任何引擎名特判比较（如 `== "doris"` / `== "mysql"` / `in ("doris", "mysql")`），运行 `uv run pytest tests/unit/test_architecture_boundaries.py` 验证门禁与反例自测全部通过

## 2. 并行轨 A（🔴 红区）：通用 SQL AST 四道硬护栏（`data/guardrails/`）

- [x] 2.1 创建 `src/datapilot/data/guardrails/models.py`，实现冻结不可变的 `TableGuardrailSpec`、`GuardrailContext`、`GuardrailResult` 与 `SqlCacheEntry` 契约，并实现绑定规范化 SQL、`UserContext.rls_policy_hash` 与 `semantic_version` 的确定性缓存 Key 计算函数
- [x] 2.2 创建 `src/datapilot/data/guardrails/engine.py` 与 `__init__.py`，实现引擎无关的 `validate_and_rewrite_sql(sql, ctx)`（四道硬护栏：① 单语句只读与危险函数 AST 拦截；② 联邦目录黑名单、授权表、`Not-in-View`、物理表 `SELECT *`、全子句禁查列与 PII 侧信道拦截及基于 `traverse_scope` 的显式投影子查询包裹式 RLS 改写，兼容 Doris `LATERAL VIEW EXPLODE` 与 CTE 别名遮蔽；③ 顶层 `AND` 合取裸列 `date`/`int_yyyymmdd` 分区裁剪与跨度限制；④ 三态可加性与主键感知双事实表 Chasm Trap 拦截）、`validate_duckdb_sql(sql, allowed_obj_ids)` 以及 SQL 缓存命中强制重过护栏入口，运行 `uv run mypy src/datapilot/data/guardrails` 验证零错误
- [x] 2.3 新增 `tests/unit/test_sql_guardrails.py`（基于真实 `sqlglot` AST，零虚假 Mock），覆盖写操作与多语句注入、危险函数、联邦目录封锁、`designer` 角色 `ORDER BY SUM(cost_micros)` 侧信道、PII 密钥列引用、`OR`/`CTE`/`UNION ALL`/`LEFT JOIN` 的 RLS 穿透对抗与子查询包裹结果校验、Doris `LATERAL VIEW EXPLODE` 改写合法性、`DATE_FORMAT(stat_date)` 与 `OR` 绕过分区及 `int_yyyymmdd` 正常放行、`AVG(non_additive)` / `SUM(semi_additive)`、双事实表非 1:1 扇出拦截 vs 7 键 1:1 精确关联放行、以及 SQL 缓存 Key 随权限哈希/语义版本失效与重验拦截，运行 `uv run pytest tests/unit/test_sql_guardrails.py` 验证全部通过

## 3. 并行轨 B（🔴 红区）：可插拔只读数仓适配器（`data/adapters/`）

- [x] 3.1 创建 `src/datapilot/data/adapters/base.py`，实现仅持密文密码且防泄漏 `__repr__` 的 `WarehouseConnectionConfig`、`CostCheckResult`、`RawQueryResult`、`WarehouseAdapter` Protocol、底层数据库异常到 `RetryableTransientError` / `RecoverableToolError` / `FailClosedError` 的分类映射，以及 `try/finally` 可靠释放游标与连接的公共封装
- [x] 3.2 创建 `src/datapilot/data/adapters/doris.py`、`mysql.py` 与 `__init__.py`：实现 `DorisAdapter`（`PyMySQL` + `asyncio.to_thread`、会话施加 `query_timeout`/`exec_mem_limit`/可选 `workload_group`、阻断黑名单外部目录、解析原生 `EXPLAIN` 命中分区上限与无条件 `NESTED LOOP JOIN`）和 `MySQLAdapter`（`SET SESSION TRANSACTION READ ONLY`、`max_execution_time`、解析 `EXPLAIN FORMAT=JSON` 拦截超阈值 `ALL` 全表扫并放行小维度表），运行 `uv run mypy src/datapilot/data/adapters` 验证零错误
- [x] 3.3 新增 `tests/unit/test_warehouse_adapters.py`（离线假连接/假游标注入），验证密码密文仅建连解密与日志/异常/repr 零明文泄漏、损坏密文建连前抛 `FailClosedError`、查询超时与超 `max_rows` 及异常路径下连接/游标 100% 释放、Doris `EXPLAIN` 分区超限与无条件 `NESTED LOOP JOIN` 拦截、MySQL `EXPLAIN FORMAT=JSON` 大表全表扫拦截与小表放行，运行 `uv run pytest tests/unit/test_warehouse_adapters.py` 验证全部通过

## 4. 并行轨 C（🟡 黄区）：不可变 Parquet、瞬时 DuckDB 与后置门禁

- [x] 4.1 创建 `src/datapilot/data/storage.py`，实现 `ParquetStore`：原子写入不可变 Zstd Parquet（同 `obj_id` 拒绝覆盖）、基于 Arrow Schema 与可选可加性映射生成 `core.DataObjectMeta`、严格根目录防路径穿越校验读取 Arrow Table 与行预览，以及按对象 TTL 清理过期文件
- [x] 4.2 创建 `src/datapilot/data/duckdb_engine.py`，实现无状态 `DuckDBEngine`：调用前复用 `validate_duckdb_sql` 拦截非只读与外部文件函数，Python 侧经 `ParquetStore` 校验读取白名单对象 Arrow Table，以 `enable_external_access=false` + `memory_limit` + `threads` 现拉 `:memory:` DuckDB 零拷贝注册只读视图完成跨源二次计算，落盘不可变 Parquet 并产出带 `upstream_ids` 的 `DataObjectMeta`，`finally` 中立即销毁实例
- [x] 4.3 创建 `src/datapilot/data/post_gates.py`，实现 `DualOutputPreview` 与双份输出截断（≤40 行、单格 ≤200 字符、总文本 ≤8,000 字符）及高敏列展示掩码脱敏、反无表常量 `SELECT NULL` 拦截、0 行结果三级单条件谓词探针 SQL 提取器，以及全路径 0-Token `verify_answer_numbers` 数字溯源核查（含原始单元格、百分数等价、单步求和/均值/差值/环比容差匹配、日期/ID/版本号/排名过滤）与确定性降级摘要函数
- [x] 4.4 新增 `tests/unit/test_parquet_duckdb.py` 与 `tests/unit/test_post_gates.py`（使用 `pytest` `tmp_path` 真跑 Parquet 与瞬时 DuckDB，不做虚假 Mock），验证不可变写保护、路径穿越拦截、TTL 清理、跨 Doris/MySQL 模拟对象 DuckDB 二次 Join 与血缘记录、尝试 `read_parquet`/`COPY` 被拒、40 行/200 字符/8,000 字符截断与 PII 掩码、`SELECT NULL` 拦截、0 行谓词探针生成、以及 0-Token 数字溯源放行合法派生值并揪出编造数字，运行两套单测验证全部通过

## 5. 汇合轨 D：统一安全执行入口 `DataExecutor` 与实库集成测试

- [x] 5.1 创建 `src/datapilot/data/executor.py` 与 `src/datapilot/data/__init__.py`，实现 `DataExecutor` 将「AST 护栏与 RLS 改写（含可选 SQL 缓存重验）→ 适配器 `check_cost` → 只读执行 → 不可变 Parquet 落盘 → 双份输出、反 `SELECT NULL` 与受控 0 行三级探针」串联为不可绕过的标准管道，并暴露 `run_warehouse_sql`、`run_duckdb_sql` 与 `verify_answer_numbers` 统一调用面
- [x] 5.2 新增 `tests/unit/test_data_executor.py`（离线假适配器 + 真实 AST 护栏 + 真实 `tmp_path` Parquet/DuckDB），端到端验证单源查询 RLS 改写→成本预检→落盘→双份输出、0 行自动三级探针（探针同样过护栏）、缓存命中必重过护栏以及两源结果交由 DuckDB 跨源 Join 与 0-Token 数字溯源完整闭环
- [x] 5.3 新增 `tests/integration/test_data_layer_live.py`（全部用例标记 `@pytest.mark.integration`，CI 离线默认排除），对接 `deploy/test-warehouse/` 隔离 MySQL 8.2 与 Doris 3.0 实跑：只读会话生效、RLS 子查询包裹真实过滤掉无权限项目行、Doris `LATERAL VIEW EXPLODE` 经 RLS 改写后正常返回、以及 Doris + MySQL 双源落 Parquet 经瞬时 DuckDB 完成真实跨库 Join

## 6. 全量离线门禁、本地 OCR 初审与红区收口核验

- [x] 6.1 按 `AGENTS.md` 提交前门禁依次执行 `uv sync --locked`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy` 与 `uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing`，确认全部离线检查与单测 100% 通过且 `src/datapilot/data` 核心路径覆盖率达标；若本地测试数仓已就绪，额外执行 `uv run pytest -m integration -v` 验真实库闭环
- [x] 6.2 对红区文件（`src/datapilot/data/guardrails/` 与 `src/datapilot/data/adapters/`）按 `.opencodereview/rule.json` 执行逐项自查/本地 `ocr delegate` 委托初审，修复全部 High/Critical 告警后再交付人工审查

## Workflow follow-up

- 完成实施与人工红区审查后，执行 `/opsx-archive` 将 `data-execution-and-guardrails` 归档合并至 `openspec/specs/`，随后推进第 2 步变更 `db-semantic-and-llm-foundation`。
