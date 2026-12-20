## Why

`src/datapilot/core/` 的全局契约与安全模型已落地，但 `src/datapilot/data/` 仍为空包，导致系统尚无法安全连接只读数仓执行查询、无法拦截越权/写操作/扇出翻倍 SQL，也无法执行跨源二次计算与防幻觉数字溯源。率先交付完整的 Layer 2 数据执行与安全护栏层（零 PG、零 LLM 依赖），可立即直连已有的独立测试数仓（MySQL 8.2 + Doris 3.0）实跑验证全链路取数安全性与跨源计算，并为后续语义层、Agent 内核与前端渲染提供确定性的安全执行地基。

## What Changes

- 引入 Layer 2 核心运行时依赖（`sqlglot[c]`、`PyMySQL`、`pyarrow`、`duckdb`）及对应的开发态静态类型存根，确保严格 `mypy` 与离线单测闭环。
- 新增 `src/datapilot/data/guardrails/`（90% 通用、引擎无关的 `sqlglot[c]` AST 四道硬护栏）：
  - ① 语法与只读闸（禁多语句、禁 DDL/DML/写操作、禁危险系统函数）；
  - ② `Not-in-View` 视野门禁、列白名单与 PII 侧信道全子句前置封锁、物理表 `SELECT *` 拦截，以及基于 `traverse_scope` 的「子查询包裹式（Subquery Wrapping）」RLS 改写；
  - ③ 顶层 `AND` 合取裸列分区裁剪闸（兼容 `DATE` 与 `INT YYYYMMDD` 分区列，禁函数包裹与混入 `OR`，强控最大跨度天数）；
  - ④ 三态可加性（`non_additive` 禁 `AVG`/`SUM`、`semi_additive` 禁沿时间维度 `SUM`）与主键感知双事实表防扇出（Chasm Trap）闸（仅放行按完整复合主键 1:1 对齐的关联），并严格区分 `FailClosedError`（安全红线止损）与 `RecoverableToolError`（可重写提示），同时提供绑定 `rls_policy_hash + semantic_version` 且命中必重过护栏的 SQL 缓存键工具。
- 新增 `src/datapilot/data/adapters/`（10% 引擎专属的可插拔只读 `WarehouseAdapter`）：
  - 抽象统一只读执行与物理成本预检协议（`WarehouseAdapter`），首批实现 `DorisAdapter`（强制 `Workload Group`、查询超时与内存限额、拉黑 `mysql_catalog.*` 外部联邦库、解析原生 `EXPLAIN` 分区命中与拦截无条件 `NESTED LOOP JOIN`）与 `MySQLAdapter`（只读事务、`max_execution_time`、解析 `EXPLAIN FORMAT=JSON` 拦截大表全表扫）；
  - 凭据解密仅在建连边界经 `core.CredentialCipher` 完成，严禁密码明文进日志/异常堆栈，连接与游标异常路径可靠释放。
- 新增不可变 Parquet 存储、无状态瞬时 `:memory:` DuckDB 二次计算与后置门禁：
  - 全量查询结果立即写入不可变 Zstd Parquet 并产出带上游血缘与 `ColumnMeta` 的 `DataObjectMeta`；
  - `DuckDB` 每次现拉现毁 `:memory:` 实例（限制内存与禁外部任意路径访问），按白名单把所需 `DataObjectMeta` 注册为临时视图完成跨 Doris/MySQL 二次计算；
  - 实现后置双份输出（LLM 仅见截断前 40 行与单格 ≤ 200 字符摘要，全量落 Parquet）、高敏 PII 列展示脱敏、0 行结果三级单条件谓词探针与反 `SELECT NULL` 拦截，以及全路径必过的确定性 0-Token `answer_numbers` 数字溯源核查。
- 新增统一编排入口 `DataExecutor`（串联 AST 护栏 → 适配器成本预检与执行 → Parquet 落盘 → 后置门禁），并扩展 `tests/unit/test_architecture_boundaries.py` 严防 `data/guardrails/` 反向依赖适配器或出现引擎特判分支。

## Capabilities

### New Capabilities
- `sql-ast-guardrails`: 引擎无关的 `sqlglot[c]` 四道 AST 前置安全护栏（只读防线、视野/列与 PII 侧信道封锁及子查询包裹式 RLS 改写、顶层合取裸列分区裁剪、三态可加性与主键感知防扇出）以及版本/权限绑定的 SQL 缓存门禁。
- `readonly-warehouse-adapters`: 可插拔只读数仓适配器协议及 Apache Doris / MySQL 实现，覆盖只读会话强制、超时与资源隔离、Doris 外部联邦库阻断、凭据防泄漏与引擎专属 `EXPLAIN` 成本预检。
- `parquet-duckdb-and-post-gates`: 不可变 Zstd Parquet 状态外置、无状态瞬时 `:memory:` DuckDB 跨源二次计算、双份输出与 PII 脱敏、空结果三级谓词探针与反 `SELECT NULL` 校验、确定性 0-Token 数字溯源门禁以及 Layer 2 统一执行入口。

### Modified Capabilities
<!-- 当前 openspec/specs/ 下尚无已归档的主规格，无存量规格需求变更。 -->

## Impact

- **依赖与打包（`pyproject.toml` / `uv.lock`）**：`[project].dependencies` 新增 `sqlglot[c]`、`PyMySQL`、`pyarrow`、`duckdb`；`[dependency-groups].dev` 新增对应类型存根并同步 `uv.lock`。
- **核心代码（`src/datapilot/data/`，含红区 `guardrails/` 与 `adapters/`）**：划分为 3 条零文件冲突的并行实现边界（`guardrails/`、`adapters/`、`storage.py + duckdb_engine.py + post_gates.py`）加 1 个薄汇合入口（`executor.py` + `__init__.py`），便于后续蜂群模式分轨并发施工与红区聚焦审查。
- **自动化测试（`tests/unit/` 与 `tests/integration/`）**：
  - L1 离线单测覆盖真实 `sqlglot` AST 红队用例（含 L2 评测对抗 SQL 模式）、`tmp_path` 真实 Parquet+DuckDB 二次计算、0-Token 数字溯源与适配器协议/成本解析（Mock 游标）；
  - L2 实库集成测试（`@pytest.mark.integration`）对接 `deploy/test-warehouse/` 实跑 Doris/MySQL 只读查询、RLS 过滤、跨源 DuckDB Join 与超时拦截。
