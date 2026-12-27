# Design

## Context

- 动机见 [proposal.md](./proposal.md)；行为契约见 `specs/semantic-governance-tools/spec.md` 与 `specs/semantic-asset-store/spec.md`。
- 现状：`src/datapilot/semantic/` 已实现 `assets.py`、`errors.py`、`release.py`、`store.py`；`pyproject.toml` 含 `pydantic`、`sqlalchemy[asyncio]`、`psycopg[binary,pool]`、`alembic`、`tzdata`。尚无 `sqlglot` 与 `pyyaml`。
- 已定约束：零数据库表迁移（复用现有 3 张表）；零大模型 API 依赖（`content_hash` + `halfvec` 向量刷新明确延后至 Spec 3）；红黄分档体检（硬伤/同义词撞车/隐私违规红牌拦截，缺 `unit`/业务表缺分区列黄牌提醒）；严格列引用检查；YAML 增量增改 + 可选 `status` 显式启停 + 极薄 `argparse` CLI。
- 风险分类：`pyproject.toml` 属 `.github/risk-rules.json` 的 `risk:red` 路径；代码实现完成后须按 `AGENTS.md` 拉起独立子 Agent 审阅红区与业务语义边界。

## Goals / Non-Goals

**Goals:**
- 体检、影响面分析、YAML 解析/差异计划/导出均写成无数据库依赖的纯函数，可高速离线单测。
- `publish()` 与 `import_yaml(dry_run=False)` 复用 `SemanticAssetStore` 现有事务风格，确保原子性与并发安全。
- 新增极薄标准库 CLI，不引入 `click`/`typer` 等额外框架依赖。

**Non-Goals:**
- `content_hash` 与 `halfvec` 向量表（归 Spec 3）。
- 数仓只读元数据自动同步、实库 `JOIN` 唯一性探针、发布冒烟预览（归 Spec 2）。
- REST API 与前端治理界面（归 Spec 5）。
- `disable_asset()` 硬拦截（保持现有行为，改由只读 `analyze_impact()` + 发布前体检兜底）。

## Decisions

### D1 代码落位与依赖

| 位置 | 职责 |
|---|---|
| `src/datapilot/semantic/errors.py` | 增补 `YamlImportError(DataPilotError)`（携带 `issues` 元组，风格与 `PublishError` 一致） |
| `src/datapilot/semantic/linter.py` | 纯函数：4 项静态体检（`LintIssue`、`LintReport`、`lint_domain_records`）+ 复用型 SQL AST 解析/安全校验助手 |
| `src/datapilot/semantic/impact.py` | 纯函数：影响面分析（`ImpactTargetType`、`ImpactItem`、`ImpactReport`、`analyze_impact_records`），复用 `linter.py` 的 SQL 表/列提取助手 |
| `src/datapilot/semantic/yaml_io.py` | 纯函数：YAML 文件/目录加载、8 分段校验、批内去重、差异计划（`ImportPlan`、`ImportItemDiff`、`plan_yaml_import`）与确定性序列化（`dump_domain_yaml`） |
| `src/datapilot/semantic/store.py` | 集成 `lint_domain()`、`publish()` 红牌阻断、`analyze_impact()`、`import_yaml(dry_run=...)` 单事务原子导入、`export_domain_yaml()` |
| `src/datapilot/semantic/cli.py` + `__main__.py` | 基于标准库 `argparse` 的极薄本地入口，Windows 自动设置 `WindowsSelectorEventLoopPolicy` |

新增依赖：`sqlglot`（优先试装 `sqlglot[c]`，若 Windows Python 3.12 无预编译 wheel 则回退纯 Python `sqlglot`；未来 Layer 2 AST 护栏直接复用）、`pyyaml`、`types-PyYAML`（dev 组，满足 `mypy`）。

### D2 静态体检与 SQL AST 校验细节

- **单一方言解析**：采用 `sqlglot` 的 `doris` 方言作为默认解析器（`doris` 兼容 MySQL 基础语法，同时支持 Doris 特有表达式如 `BITMAP_UNION_COUNT`、`APPROX_COUNT_DISTINCT`），避免在语义体检层引入引擎分支。
- **两类 SQL 校验**：
  - 完整查询类（`table.view_sql`、`composite.reference_sql`、`verified_query.sql`）：直接 `sqlglot.parse(sql, read="doris")`，要求恰好 1 条非空语句且根节点为只读查询（`Select` / `Union` / `Subquery` / `With` 等，严禁 `Insert` / `Update` / `Delete` / `Drop` / `Alter` / `Create` / `Truncate` / `Command` 等）。
  - 表达式类（`table.default_filter`、`join.extra_condition`、`route.expression`、`route.filter`、`rule.sql_condition`）：若原始字符串含 `;`（非字符串字面量内，直接经 `sqlglot.parse` 检测到 >1 语句或非法语法），则包一层 `SELECT (<expr>)` 解析校验，既复用完整 AST 检查，又拦截 `1=1) OR 1=1; DROP TABLE x --` 这类注入式闭合与多语句。
  - 危险函数黑名单（AST `Anonymous` / `Func` 名转小写比对）：`sleep`、`benchmark`、`load_file`、`sys_exec`、`sys_eval`、`pg_sleep`、`pg_read_file`，以及 `INTO OUTFILE` / `INTO DUMPFILE` 节点。
- **隐私列 AST 比对限定同表上下文**：
  - `table.default_filter` 只对比该表自身的 `pii`/`confidential` 列名；
  - 单表指标 `route.expression` 与 `route.filter` 只对比 `route.table_ref` 对应的 `pii`/`confidential` 列名；
  - `ValueAnchor` 直接按 `(table_ref, column_name)` 精确匹配；
  - 避免跨表同名列（如表 A 的 `email` 是 `pii`，表 B 的 `email` 是 `normal`）产生误报。
- **名称/同义词归一化**：`" ".join(text.strip().split()).lower()`。检查作用域：同模块绑定表间、同表字段间、同列 `ValueAnchor`（对比 `label` 与 `synonyms`）间、同模块指标间、同模块规则间。
- **复合指标循环依赖检测**：在同模块启用态 `CompositeMetricAsset` 的 `depends_on_metrics` 图上做标准三色 DFS，发现自环或回边时输出可读链路（如 `a -> b -> a`）。
- **与 `release.py` 分工**：`build_release_package()` 仍保留"模块/绑定表缺失或停用"检查以保持离线打包纯函数自包含；`store.publish()` 在同一事务内先调 `lint_domain_records()`，有红牌（`error`）即抛 `PublishError`（`issues` 携带全部红牌消息，黄牌仅记录不阻断），再调 `build_release_package()` 落快照。

### D3 影响面遍历与 SQL 引用匹配

- **表名匹配**：黄金案例 `verified_query.sql` 经 `sqlglot` AST 提取所有 `exp.Table` 节点，支持按完整 `db.table`、去库名后的短表名匹配（当同一模块存在同名不同库表时，有库名修饰的引用仅精确匹配对应 `db.table`）。解析失败的 SQL 在影响面中静默跳过不崩溃（语法问题由体检捕获）。
- **列引用匹配**：单表指标检查 `route.dimensions` 集合匹配，以及 `route.expression` / `route.filter` AST 中 `exp.Column.name` 小写匹配；所属表检查 `partition_column` 与 `default_filter` AST 列名匹配。
- **递归防环**：复合指标与规则的反向依赖遍历统一维护 `visited` 集合与 BFS 层级（第 1 层 `direct=True`，后续层 `direct=False`），确保有环数据时有限终止且不重复条目。
- **纯只读范围**：`store.analyze_impact()` 在单一事务/连接内读取编辑区（目标存在性检查不限状态或按要求：目标在编辑区不存在抛 `NotFoundError`，下游扫描仅取 `status='active'` 资产）。

### D4 YAML 结构、差异模型与往返一致性

- **统一文档结构**：
  ```yaml
  domains: [...]
  tables: [...]
  columns: [...]
  value_anchors: [...]
  joins: [...]
  metrics: [...]
  rules: [...]
  verified_queries: [...]
  ```
- **输入解析**：使用 `yaml.safe_load`（禁止 `yaml.load` 防止反序列化代码执行）。空文件视为 `{}`（允许但不报错）；顶层非 mapping 或出现 8 个段名以外的键抛 `YamlImportError`。目录模式仅扫描直接子文件或递归 `*.yaml`/`*.yml`（约定递归 `rglob` 并按相对路径字典序排序，确保子目录分组也可用）。
- **状态剥离与差异比对**：
  - 每条记录若是 mapping 且含 `status` 键，则取出校验是否为 `"active"` / `"disabled"`，再将剩余字段送入 `validate_asset(asset_type, payload, ignore_extra=False)`。
  - 与库内现有 `StoredAsset` 对比时，使用 `asset.model_dump(mode="json")` 做规范化 JSON 相等比较，并列出顶层变动字段名列表 `changed_fields`；只有内容或目标状态真正变化时才执行写库，完全无变化时归入 `unchanged` 且**不刷新 `updated_by`/`updated_at`**。
  - 未写 `status` 且库内已有记录为 `disabled` 时：保留原 `disabled` 状态，并往 `disabled_warnings` 写入该资产类型与身份证提示。
- **确定性导出**：固定 8 段顺序，每段内按 `compute_asset_key(asset)` 升序，使用 `yaml.safe_dump(..., allow_unicode=True, sort_keys=False)` 保留模型字段自然阅读顺序，保证 `中文` 不被转义为 `\uXXXX` 且重新导入零变更。

### D5 事务与并发边界

- `store.publish()`：保持现有 `REPEATABLE READ` 隔离级别单事务，在事务内执行 `_load_domain_records()` → `lint_domain_records()` → 有 `error` 则抛 `PublishError`（事务无写入直接退出）→ `build_release_package()` → INSERT 快照 → UPSERT 生效指针。
- `store.import_yaml()`：
  - `dry_run=True`：在只读连接内拉取候选批内涉及的 `(asset_type, asset_key)` 现有记录，纯函数计算 `ImportPlan` 返回。
  - `dry_run=False`：在 `async with self._engine.begin() as conn:` 单事务内读取现有记录、计算 `ImportPlan`、仅对 `created`/`updated`/`status_changes` 执行写入（复用共享内部 helper 避免与 `upsert_asset` / `_set_asset_status` 逻辑分叉），任一异常自动整体回滚。

### D6 极薄 CLI 约定

- `python -m datapilot.semantic <subcommand>`（通过 `src/datapilot/semantic/__main__.py` 调用 `cli.main()`）。
- 全局或子命令参数支持 `--database-url`（默认 `DATAPILOT_DATABASE_URL`）、`--actor`（默认 `DATAPILOT_ACTOR`，仅写操作 `import`/`publish`/`rollback` 必填）。
- 输出简洁可读的中文摘要（红/黄牌、影响面层级、导入差异计数）；退出码 `0` 表示成功，`1` 表示业务/体检红牌/参数或配置错误。
- CLI 测试在 `tests/unit/test_semantic_cli.py` 中覆盖参数解析与错误退出码，并配合本地 PG 端到端 smoke 验收。

## Risks / Trade-offs

- **`tests/unit/test_semantic_store.py` 现有种子数据不满足严格列引用** → 该文件 `_seed_realtime_module` 原本只插了 `cost_micros` 一列，未插 `stat_date`、`asset_type`、`project_id`、`id`。更新种子数据补齐这 4 个 `ColumnAsset` 后，既有 12 条存储测试可自然通过严格体检，同时保留"少一列即红牌拦发布"的新增用例。
- **`sqlglot[c]` 在 Windows Python 3.12 上可能没有预编译 wheel 导致安装需要 C 编译器** → Task 1.1 优先验证 `uv add "sqlglot[c]"`；若无 wheel 失败，立即回退纯 Python `sqlglot`（不影响任何功能与 API）。
- **改动涉及 `pyproject.toml`（`risk:red`）且预计代码量可能接近或超过 400 行** → 按 `tasks.md` 分为 2 批提交（先纯离线模块 + 依赖，再 PG 存储集成 + CLI），全部验证通过后按 `AGENTS.md` 拉起独立子 Agent 仅审红区与业务语义边界。
- **表达式 SQL 包装校验的边界（如 Doris 特有语法未被 `sqlglot` 覆盖）** → 本 change 采用 `doris` 方言覆盖绝大多数 SQL；后续在 `tianji_bi` 真实 YAML 导入中如遇合法语法误报，按具体语法补回归用例并沉淀调整。

## Migration Plan

- **零数据库迁移**：复用既有 3 张表结构，无需新建或修改 Alembic 迁移。
- **上线/回退**：更新依赖锁并发布代码即可；若需回退，直接回退提交即可，已发布的快照与编辑区数据 100% 兼容。
