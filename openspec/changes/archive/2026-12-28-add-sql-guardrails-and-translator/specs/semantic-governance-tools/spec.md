## MODIFIED Requirements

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
