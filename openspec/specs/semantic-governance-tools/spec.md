# semantic-governance-tools Specification

## Purpose

Provides pre-publish four-item static linting with error/warning severity, read-only downstream impact analysis, incremental 8-section YAML import/export with dry-run diff previews, and a thin local governance CLI for the DataPilot semantic layer.

## Requirements

### Requirement: Pre-publish static linting
系统 SHALL 提供纯函数及存储层只读入口，对单个报表模块的待发布资产执行 4 项静态体检，并将问题按严重级别分为红牌（`error`）与黄牌（`warning`）：

1. **引用完整性（`error`）**：模块或绑定表缺失/停用；单表指标 `route.table_ref` 越出模块绑定表或同一指标内 `route.table_ref` 重复；复合指标 `depends_on_tables` 越出模块绑定表、`depends_on_metrics` 缺失/停用、自依赖或形成循环依赖（如 A→B→A）；规则 `bound_table_refs` 越出模块绑定表或 `bound_metric_codes` 缺失/停用；**严格列引用**——`table.partition_column`、`value_anchor.column_name`、`join.on` 左右列与 `route.dimensions` 所指列均 MUST 在对应表的启用 `ColumnAsset` 中存在。
2. **名称与同义词撞车（`error`）**：将名称与 `synonyms` 归一化（去首尾空白、折叠连续空白、转小写）后，同模块绑定表之间、同表字段之间、同列编码之间、同模块指标之间、同模块规则之间出现重复名称/同义词，或任一同义词去空白后为空字符串，均 MUST 报红牌。
3. **SQL 语法安全白名单（`error`）**：使用 `sqlglot` 检查全部手写 SQL 片段——表达式类（`table.default_filter`、`join.extra_condition`、`route.expression`、`route.filter`、`rule.sql_condition`）与完整查询类（`table.view_sql`、`composite.reference_sql`、`verified_query.sql`）；语法错误、分号多语句、DDL/DML 写操作及危险函数（`SLEEP`、`BENCHMARK`、`LOAD_FILE`、`INTO OUTFILE` 等）均 MUST 报红牌。
4. **权限与单位声明完整性（`error` + `warning`）**：
   - `error`：隐私等级为 `pii` 或 `confidential` 的列绑定了启用的 `ValueAnchor`，或在所属表的 `default_filter`、或引用该表的单表指标 `expression` / `filter` 的 SQL AST 中被直接引用；
   - `warning`（仅提醒不阻断发布）：指标缺少 `unit`、填写了 `conversion_hint` 的字段缺少 `unit`、`category="business"` 的数据表缺少 `partition_column`。

#### Scenario: 严格列引用缺失报红牌
- **WHEN** 某模块的数据表配置了 `partition_column: stat_date`（或关联边 `join.on` / `value_anchor` / `route.dimensions` 引用了某列），但编辑区缺少该表对应的启用 `ColumnAsset`
- **THEN** 静态体检返回 `error` 级问题并指出具体资产、字段与缺失列名

#### Scenario: 复合指标循环依赖报红牌
- **WHEN** 同模块内复合指标 `a` 依赖 `b`，`b` 又依赖 `a`（或 `a` 依赖自身）
- **THEN** 静态体检返回 `error` 级问题并指出循环依赖链路

#### Scenario: 同模块同类资产同义词撞车报红牌
- **WHEN** 同一模块下指标「广告消耗」与「总成本」均配置了同义词 `"花费"`（含大小写或多余空格差异）
- **THEN** 静态体检返回 `error` 级问题并指出冲突词与涉及的两条资产

#### Scenario: 非法或写操作 SQL 片段报红牌
- **WHEN** 规则 `sql_condition` 含 `1=1; DROP TABLE x` 或指标 `expression` 含 `SLEEP(5)` 或存在语法错误
- **THEN** 静态体检返回 `error` 级问题并指出具体资产与原因

#### Scenario: 隐私列误配编码字典或出现在指标公式报红牌
- **WHEN** 字段 `phone` 的隐私等级为 `pii`，但存在针对 `phone` 的启用 `ValueAnchor`，或在同表指标公式/`default_filter` 中直接引用了 `phone`
- **THEN** 静态体检返回 `error` 级问题并指出隐私违规

#### Scenario: 缺单位与业务表缺分区列仅报黄牌
- **WHEN** 模块中所有硬性规则均通过，但存在未填 `unit` 的指标、有 `conversion_hint` 却缺 `unit` 的列、或未填 `partition_column` 的业务表
- **THEN** 静态体检仅返回 `warning` 级问题，`has_errors` 为 `false`，不阻断发布

### Requirement: Read-only impact analysis
系统 SHALL 提供纯只读的影响面分析能力（不阻止 `disable_asset()` 执行），支持按目标类型（`table`、`column`、`metric`）与标识查询修改或停用该目标时波及的编辑区启用态下游资产，并区分直接依赖（`direct=true`）与传递依赖（`direct=false`）；目标资产在编辑区不存在时 MUST 抛出 `NotFoundError`。

- **查询 `table`**：返回绑定该表的模块、该表的字段与编码翻译、左右任一端引用该表的关联边、使用该表的单表指标、直接或经子指标/子表递归依赖该表的复合指标、绑定该表或受波及指标的规则，以及 SQL AST 引用该表名的黄金案例。
- **查询 `column`**：返回所属表 `partition_column` 或 `default_filter` 引用、绑定该列的编码翻译、`join.on` 引用该列的关联边、`dimensions` 或表达式/过滤引用该列的单表指标、以及这些单表指标的递归下游复合指标。
- **查询 `metric`**：返回同模块内直接及递归传递依赖该指标的复合指标（遍历须防环）、以及绑定该指标或受波及下游指标的规则。

#### Scenario: 查询数据表影响面覆盖递归复合指标与黄金案例
- **WHEN** 表 `ads_daily` 被模块 `realtime` 绑定、被单表指标 `ad_spend` 使用、复合指标 `roas` 依赖 `ad_spend`、复合指标 `roas_index` 依赖 `roas`，且黄金案例 `daily_spend` 的 SQL 引用了 `ads_daily`
- **THEN** 影响面结果包含 `realtime`、`ad_spend`（直接）、`roas`（传递）、`roas_index`（传递）与 `daily_spend`（直接）

#### Scenario: 查询字段影响面精准定位引用处
- **WHEN** 字段 `cost_micros` 被单表指标 `ad_spend` 的表达式引用且复合指标 `roas` 依赖 `ad_spend`
- **THEN** 影响面结果包含 `ad_spend`（直接）与 `roas`（传递），不包含同表未引用 `cost_micros` 的其他指标

#### Scenario: 复合指标存在环时影响面遍历不死循环
- **WHEN** 指标 `a` 与 `b` 互为依赖，对 `a` 执行影响面查询
- **THEN** 查询正常结束且不重复列出已访问节点

#### Scenario: 查询不存在的目标失败
- **WHEN** 对编辑区中不存在的表、字段或指标执行影响面查询
- **THEN** 操作失败并抛出 `NotFoundError`

### Requirement: YAML incremental import with dry-run preview and atomic commit
系统 SHALL 支持从统一 8 分段 YAML 导入语义资产：顶层仅允许可选复数段名 `domains`、`tables`、`columns`、`value_anchors`、`joins`、`metrics`、`rules`、`verified_queries`，出现未知顶层段名、非法 YAML 语法或类型错误时 MUST 抛出 `YamlImportError`。输入 SHALL 同时支持单个 YAML 文件与目录（按字典序稳定读取 `*.yaml` 与 `*.yml`）。每条记录可携带可选 `status: active | disabled`，剥离 `status` 后按严格资产契约校验；同批输入内出现重复 `(asset_type, asset_key)` MUST 提前报错并拒绝整批导入。

导入语义 MUST 为增量增改：
- 绝不隐式停用或删除文件中未出现的库内资产；
- 记录未写 `status` 时，首次新增默认为 `active`，更新已有记录时 MUST 保留库内原 `status`（若原为 `disabled`，MUST 在预览结果的 `disabled_warnings` 中显式提示不会自动复活）；
- 记录显式写了 `status` 时，按指定状态创建或切换；
- 内容与状态均未变化时跳过写入且不刷新审计时间与操作人。

系统 MUST 支持 `dry_run=true` 差异预览（返回新增 `created`、内容变更 `updated` 及具体变动字段名、状态变更 `status_changes`、无变化跳过 `unchanged`、以及 `disabled_warnings`）而不写入数据库；`dry_run=false` MUST 在单个数据库事务内原子提交，任一校验或写入失败 MUST 整体回滚，编辑区不得留下部分改动。

#### Scenario: 干跑预览列出新增、变更字段与未复活提醒且不落库
- **WHEN** 以 `dry_run=true` 导入包含 1 条新指标、1 条改名指标、1 条未写 `status` 且库内为 `disabled` 的规则更新、以及 1 条完全一致记录的 YAML
- **THEN** 返回预览摘要准确归类 `created`、`updated`（含 `name` 变动字段）、`disabled_warnings` 与 `unchanged`，且数据库编辑区无任何变化

#### Scenario: 增量导入不影响文件外旧资产
- **WHEN** 库内已有 3 条指标，导入仅包含 1 条新指标的 YAML
- **THEN** 成功后库内共有 4 条启用指标，原 3 条指标内容与更新时间不变

#### Scenario: 显式写入 status 可恢复启用或停用
- **WHEN** 导入 YAML 中为某条已停用资产显式填写 `status: active`
- **THEN** 导入后该资产恢复为启用状态并在 `status_changes` 中记录变更

#### Scenario: 批内重复身份证或单条非法导致整批回滚
- **WHEN** 目录内两个 YAML 文件包含相同 `(asset_type, asset_key)`，或第 2 条记录校验失败
- **THEN** 导入抛出错误且数据库保持导入前状态，不留半批写入

### Requirement: Deterministic module YAML export
系统 SHALL 支持按 `domain_code` 将单个报表模块关联的编辑区资产导出为确定性排序的单个 YAML 文档（包含模块本身、绑定表、绑定表字段与编码翻译、两端都在绑定表且作用域为全局或本模块的关联边、模块指标/规则/黄金案例）。目标模块不存在时 MUST 抛出 `NotFoundError`。默认仅导出启用态资产并省略 `status` 键；当显式传入 `include_disabled=true` 时，包含停用态资产并为停用项输出 `status: disabled`。顶层段序与段内资产顺序（按 `asset_key`）MUST 固定确定；导出后的 YAML 直接重新导入同一编辑区时 MUST 识别为全部无变化（`unchanged`）。

#### Scenario: 导出默认排除停用项并支持显式包含
- **WHEN** 模块含 1 条停用规则，分别以默认模式与 `include_disabled=true` 导出
- **THEN** 默认导出不含该停用规则且启用项无 `status` 键；`include_disabled=true` 导出包含该规则并标注 `status: disabled`

#### Scenario: 导出再导入零变更往返一致
- **WHEN** 导出一个健康模块为 YAML 后立即对该 YAML 执行 `dry_run=true` 导入
- **THEN** `created`、`updated`、`status_changes` 均为空，所有记录均归为 `unchanged`

### Requirement: Thin local semantic CLI
系统 SHALL 通过 `python -m datapilot.semantic` 提供基于标准库 `argparse` 的极薄本地命令行入口，支持以下子命令：
- **治理与发布**：`import`（支持 `--dry-run`）、`export`（支持 `--output` 与 `--include-disabled`）、`lint`、`impact`（支持 `--type table|column|metric` 与 `--target`）、`publish`、`rollback`（支持 `--version`）；其中 `publish` 与 `rollback` 在环境变量配置了 Embedding 服务时自动触发事务外增量刷向量并打印同步摘要（未配置时提示跳过，接口异常时不阻断发布成功但明确打印失败告警与补刷建议）；
- **向量同步与重建**：`sync-embeddings`（按 `--domain` 对当前生效发布包执行幂等增量补刷）、`rebuild-embeddings`（支持可选 `--domain`，不传则对全库所有已发布模块强制全量重算向量）；
- **在线检索与路网调试**：`retrieve`（按 `--query` 与可选 `--domain` 执行模块锁定/混合检索并打印检索模式、命中指标/表/规则/编码翻译/局部路网、极简目录与阻断告警）、`expand-table`（按 `--domain` 与 `--table` 点名展开单表字段、水位线、规则与 1 跳 Join 边）、`join-paths`（按 `--domain`、`--from`、`--to` 与可选 `--max-hops` / `--max-paths` / `--offset` 查询候选连表路径）；
- **SQL 护栏与安全试跑调试**：`check-sql`（按 `--domain`、`--sql` 或 `--sql-file`，以及可选 `--rls dim=v1,v2` / `--rls-bypass` / `--dialect` / `--table` 离线执行关口 2 AST 4 道硬门禁，打印通过/拦截原因、改写后安全 SQL、绿/黄双标与列血缘，不执行数仓查询）、`run-sql`（按 `--domain`、`--datasource`、`--sql` 或 `--sql-file` 与可选 `--rls` / `--rls-bypass` / `--max-rows` 完整执行 5 道护栏 + 实库执行 + 关口 3 脱敏与前厅中文翻译，打印双轨结果、绿/黄标、水位线提醒与 0 行拼写建议）；
- **密钥与数据源管理**：`generate-key`（输出新生成的 Fernet 主密钥）、`datasource-set`（保存/更新数据源配置，密码 MUST 通过 `--password-env <ENV_VAR>`、`--empty-password` 或交互式 `getpass` 读取，严禁提供明文 `--password` 命令行参数以防泄露进命令历史）、`datasource-list`（支持 `--include-disabled`，严禁打印密码明文或密文）、`datasource-disable`、`datasource-enable`；
- **数仓同步与水位线**：`sync`（支持 `--datasource`、可选 `--database`、可重复 `--table` / `--prefix` 或 `--all-tables`，以及 `--dry-run` 差异预览）、`watermark`（支持按 `--domain` 或可重复 `--table` 刷新并打印最新数据日期）；
- **实库探针与漂移监测**：`probe-join`（按 `--join-key` 实库测通关联边唯一性与扇出风险）、`smoke`（按 `--domain` 对本次新增/改动的单表指标跑最新 1 天分区冒烟预览）、`drift-check`（支持 `--datasource` / 可重复 `--table` 触发轻量结构指纹巡检并输出新增与自动消解的漂移告警）、`drift-list`（支持可选 `--domain` 与 `--include-resolved` 查看当前阻断中的列级漂移清单）。

数据库连接串 MUST 从 `--database-url` 或环境变量 `DATAPILOT_DATABASE_URL` 读取（仅 `generate-key` 无需数据库连接），操作人从 `--actor` 或环境变量 `DATAPILOT_ACTOR` 读取（所有写操作必填）；Embedding 配置从 `DATAPILOT_EMBED_*` 环境变量读取且严禁在命令行输出中打印 API Key；Windows 下运行前 MUST 配置 `WindowsSelectorEventLoopPolicy` 以兼容 `psycopg3` 异步驱动；执行异常、配置缺失、`lint` 存在红牌（`error`）、`probe-join` 检测到与声明基数冲突的扇出翻倍、或 `check-sql` / `run-sql` 被护栏拦截时 MUST 返回非零退出码。

#### Scenario: CLI 执行 lint 发现红牌返回非零退出码
- **WHEN** 对存在红牌问题的模块执行 `python -m datapilot.semantic lint --domain realtime`
- **THEN** 输出问题列表并以非零退出码结束

#### Scenario: CLI 执行 import --dry-run 不修改数据库
- **WHEN** 执行 `python -m datapilot.semantic import path/to/file.yaml --dry-run`
- **THEN** 输出差异预览摘要且退出码为 0，编辑区数据未被改动

#### Scenario: CLI 生成主密钥与列出数据源不暴露密码
- **WHEN** 依次执行 `python -m datapilot.semantic generate-key` 与 `python -m datapilot.semantic datasource-list`
- **THEN** `generate-key` 无需数据库连接即输出合法 Fernet 密钥且退出码为 0；`datasource-list` 输出数据源代号、引擎、地址与状态，绝不包含密码明文或密文

#### Scenario: CLI 执行 sync --dry-run 预览同步差异且未传过滤条件报错
- **WHEN** 执行 `python -m datapilot.semantic sync --datasource doris_main --prefix ads_ --dry-run`，以及执行未带 `--table`/`--prefix`/`--all-tables` 的 `sync`
- **THEN** 带 `--prefix ads_ --dry-run` 输出新增初稿与结构变更预览且不写入数据库、退出码为 0；未传任何选表过滤条件时返回非零退出码并提示明确原因

#### Scenario: CLI 执行 probe-join 检出扇出冲突返回非零退出码
- **WHEN** 对声明 `many_to_one` 但右表存在重复键的关联边执行 `python -m datapilot.semantic probe-join --join-key "<join_asset_key>"`
- **THEN** 输出重复键样例与基数不匹配提示，并以非零退出码结束

#### Scenario: CLI 执行 smoke 与 drift-check 输出清晰摘要
- **WHEN** 依次执行 `python -m datapilot.semantic smoke --domain realtime`、`drift-check --datasource doris_main` 与 `drift-list --domain realtime`
- **THEN** `smoke` 打印改动单表指标的 1 天实测值与复合指标跳过提示；`drift-check` 与 `drift-list` 打印受损资产的列级漂移原因且退出码为 0

#### Scenario: CLI 执行 sync-embeddings 与 rebuild-embeddings 并在未配置模型时报错
- **WHEN** 未设置 `DATAPILOT_EMBED_*` 环境变量执行 `sync-embeddings --domain realtime`，以及配置好客户端后分别执行 `sync-embeddings --domain realtime` 与 `rebuild-embeddings`
- **THEN** 未配置时返回非零退出码并提示缺失的 Embedding 环境变量；配置就绪后输出嵌入/复用/跳过/清理统计且退出码为 0，输出绝不包含 API Key

#### Scenario: CLI 执行 retrieve、expand-table 与 join-paths 输出可读检索与选路结果
- **WHEN** 依次执行 `python -m datapilot.semantic retrieve --query "昨天美区广告消耗"`、`expand-table --domain realtime --table doris_main:tianji_bi.ads_daily` 与 `join-paths --domain realtime --from doris_main:tianji_bi.ads_daily --to doris_main:tianji_bi.projects`
- **THEN** 三条命令均退出码为 0 并分别清晰输出模块锁定/反问结果、表字段/水位线展开详情与候选连表路径

#### Scenario: CLI 执行 check-sql 与 run-sql 预览护栏改写与前厅中文结果
- **WHEN** 分别执行 `python -m datapilot.semantic check-sql --domain realtime --sql "SELECT stat_date, SUM(cost_micros)/1000000.0 AS ad_spend FROM tianji_bi.ads_daily WHERE stat_date='2026-12-26' GROUP BY stat_date" --rls country=US` 与非法 `SELECT *` 的 `check-sql`，以及对合法 SQL 执行 `run-sql --domain realtime --datasource doris_main --sql "..." --rls country=US`
- **THEN** 合法 `check-sql` 返回退出码 0 并打印含 RLS 子查询的改写 SQL 与绿/黄标；非法 `SELECT *` 返回非零退出码并打印拦截原因；合法 `run-sql` 跑完 5 闸并打印脱敏与中文翻译后的展示结果，退出码为 0

### Requirement: Pre-publish warning for non-standard Chinese unit labels
发布前 4 项静态体检（`lint_domain_records`）SHALL 在 `privacy_and_unit` 分类下对启用态字段与指标的非标准中文 `unit` 发出 `warning` 级别提醒（`code="nonstandard_unit_label"`），指出对应国际标准码建议（如 `美元`→`USD`、`人民币`→`CNY`、`百分比`→`'%'`/`ratio_0_1`、`次`/`人`→`count`），且仅提醒不阻断发布。

#### Scenario: Chinese unit labels emit non-blocking warning with standard code hint
- **WHEN** 待发布模块中的字段或指标配置了中文 `unit`（如 `美元`、`人民币`、`百分比`、`次` 或 `微元`）
- **THEN** 静态体检返回 `ok=True`（`has_errors=False`），并在 `warnings` 中输出 `nonstandard_unit_label` 提示与英文标准码建议

#### Scenario: Canonical English unit codes emit zero nonstandard unit warnings
- **WHEN** 待发布模块中的字段与指标均使用英文国际标准码（如 `USD`、`CNY`、`%`、`ratio_0_1`、`count`、`multiplier`）
- **THEN** 静态体检不产生任何 `nonstandard_unit_label` 警告
