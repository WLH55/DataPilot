## MODIFIED Requirements

### Requirement: Thin local semantic CLI
系统 SHALL 通过 `python -m datapilot.semantic` 提供基于标准库 `argparse` 的极薄本地命令行入口，支持以下子命令：
- **治理与发布**：`import`（支持 `--dry-run`）、`export`（支持 `--output` 与 `--include-disabled`）、`lint`、`impact`（支持 `--type table|column|metric` 与 `--target`）、`publish`、`rollback`（支持 `--version`）；
- **密钥与数据源管理**：`generate-key`（输出新生成的 Fernet 主密钥）、`datasource-set`（保存/更新数据源配置，密码 MUST 通过 `--password-env <ENV_VAR>`、`--empty-password` 或交互式 `getpass` 读取，严禁提供明文 `--password` 命令行参数以防泄露进命令历史）、`datasource-list`（支持 `--include-disabled`，严禁打印密码明文或密文）、`datasource-disable`、`datasource-enable`；
- **数仓同步与水位线**：`sync`（支持 `--datasource`、可选 `--database`、可重复 `--table` / `--prefix` 或 `--all-tables`，以及 `--dry-run` 差异预览）、`watermark`（支持按 `--domain` 或可重复 `--table` 刷新并打印最新数据日期）。

数据库连接串 MUST 从 `--database-url` 或环境变量 `DATAPILOT_DATABASE_URL` 读取（仅 `generate-key` 无需数据库连接），操作人从 `--actor` 或环境变量 `DATAPILOT_ACTOR` 读取（所有写操作必填）；Windows 下运行前 MUST 配置 `WindowsSelectorEventLoopPolicy` 以兼容 `psycopg3` 异步驱动；执行异常、配置缺失或 `lint` 存在红牌（`error`）时 MUST 返回非零退出码。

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
