# warehouse-probes-and-drift Specification

## Purpose

Provides live read-only JOIN key uniqueness/fan-out probing, pre-publish 1-day partition metric smoke previews, three-in-one schema drift detection with column-level incompatible asset isolation, and automatic drift resolution upon schema recovery or domain republish.

## Requirements

### Requirement: Live JOIN key uniqueness and fan-out probing
系统 SHALL 提供只读实库 `JOIN` 探针，基于有向关联边（`left_table_ref -> right_table_ref`）验证连表是否会放大左表行数，并与当前声明的 `cardinality` 对比输出清晰结论与样例：

- **普通无条件或仅过滤右表的边**：
  - 对 `many_to_one`（或 `one_to_many` / `many_to_many`）：仅查询右表关联键的 `COUNT(*)`、`COUNT(DISTINCT right_keys)`、空键行数及最多 5 条重复键值样例（不扫描左大表），据此判定 `right_key_unique`；
  - 对声明为 `one_to_one` 的边：同时检验右表键与左表键唯一性，任一侧存在重复键均报告与 `one_to_one` 不一致；
- **同源且带跨表 `extra_condition`（如日期区间对齐）的边**：在左表存在分区列时取最新 1 天分区（无分区小表直接取左表，且 `extra_condition` 须通过只读表达式安全校验），实测 `LEFT JOIN` 前后的左表行数（`left_rows` vs `joined_rows`），当 `joined_rows > left_rows` 时判定存在扇出翻倍风险；
- **跨数据源带跨表 `extra_condition` 的边**：因单库无法直接 `JOIN`，退回仅测右表键唯一性并在说明中提示跨源须走本地 DuckDB 预聚合；
- **基数一致性与反向提醒**：当声明为 `many_to_one` 或 `one_to_one` 但实测会放大左表行数时，MUST 标记 `matches_declared=false` 并给出可读告警（含提示核对是否写反左右表方向或漏配区间条件）。

#### Scenario: 普通字典表右表键唯一测通成功
- **WHEN** 对 `ads_daily -> projects`（`cardinality="many_to_one"`，无 `extra_condition`）执行 `probe_join`，且 `projects.project_id` 无重复值
- **THEN** 仅向右表发送只读聚合探针，`right_key_unique=true`、`fanout_detected=false`、`matches_declared=true`，且不扫描左表

#### Scenario: 右表存在重复键被揪出并返回最多 5 个样例
- **WHEN** `projects.project_id` 存在 2 行重复的 `101`，对声明 `many_to_one` 的边执行 `probe_join`
- **THEN** 返回 `right_key_unique=false`、`fanout_detected=true`、`matches_declared=false`，并在 `duplicate_samples` 中列出重复键 `101` 与重复次数（最多 5 条）

#### Scenario: 带跨表日期区间条件的同源边通过最新 1 天分区实测验证无翻倍
- **WHEN** 对带 `l.stat_date BETWEEN r.start_date AND r.end_date` 的 `ads_daily -> config_project_target_roi` 执行 `probe_join`，右表同一 `project_id` 有多月记录但左表最新 1 天分区 `LEFT JOIN` 后行数与原左表一致
- **THEN** 返回 `probe_mode="left_join_1d"`、`fanout_detected=false`、`matches_declared=true`；若区间配重叠导致 `joined_rows > left_rows` 则返回 `fanout_detected=true`、`matches_declared=false`

#### Scenario: 声明 one_to_one 时同时校验左右表唯一性
- **WHEN** 对 `cardinality="one_to_one"` 的边执行 `probe_join`，右表键唯一但左表键存在重复
- **THEN** 返回 `left_key_unique=false`、`matches_declared=false`，提示左表键不唯一

### Requirement: Pre-publish 1-day partition metric smoke preview
系统 SHALL 提供独立的发布前改动指标实库冒烟预览能力 `smoke_preview_domain(domain_code)`（不将数仓网络调用硬绑进 `publish()` 的 PostgreSQL 事务中），帮助发布人在发布前肉眼确认真实数值量级：

- **只测改动项**：对比模块编辑区当前启用指标与模块当前线上生效快照（`active_release`）；若从未发布过，则全部启用指标视为新增；若已有生效快照，则仅挑选新增指标以及计算路由（`table_ref` / `expression` / `filter`）或复合依赖/参考 SQL 发生实质变动的指标（未改动的旧指标自动跳过，仅改中文名/同义词未改计算逻辑的不浪费数仓查询）；
- **单表指标 1 天分区实算**：对每个改动单表指标的每条变动 `route`，先通过 `parse_safe_expression` 校验表达式、表 `default_filter` 与路由 `filter`；若该表配置了 `partition_column`，取最新 1 天分区值（优先读 `warehouse_table_states.watermark_date`，缺失时自动即时探测 `MAX(partition_column)`）拼装 `WHERE <partition_col> = %s` 执行 `SELECT (<expression>) AS metric_value, COUNT(*) AS row_count` 返回真实数值、单位、命中行数与所用日期；无分区列的小表直接不加分区条件执行聚合试算；
- **复合指标安全跳过**：跨表或衍生复合指标（`CompositeMetricAsset`）统一返回 `status="skipped"` 并提示人工核验 `reference_sql`，避免把跨源（Doris + MySQL）SQL 发往单库产生误报；
- **单路由报错隔离**：单条路由执行超时或数仓报错时，该条目返回 `status="error"` 及可读错误信息，不中断同批其余改动指标的冒烟预览。

#### Scenario: 仅试算本次新增与改公式的指标，未改指标不查库
- **WHEN** 模块已发布 `v1` 含指标 `ad_spend` 与 `clicks_cnt`，本次编辑区仅修改 `ad_spend` 的公式（如误写为 `SUM(cost_micros) / 10000.0`）并新增 `ctr`，`clicks_cnt` 未改动
- **THEN** 冒烟预览仅对 `ad_spend` 与 `ctr` 发出最新 1 天分区实库查询并返回真实计算值与命中行数，`clicks_cnt` 不产生任何数仓查询

#### Scenario: 复合指标标记跳过且单条报错不影响其余条目
- **WHEN** 待发布变动同时包含 1 个健康单表指标、1 个复合指标 `roas` 与 1 个表尚未有数据的空分区单表指标
- **THEN** 健康单表指标返回 `status="ok"` 与真实数值，复合指标返回 `status="skipped"`，空分区表返回 `status="ok"`（`row_count=0`、`value=None`）且整体不崩溃

### Requirement: Three-in-one schema drift detection and column-level incompatible isolation
系统 SHALL 提供三合一改表结构漂移监测引擎，并将受影响的线上资产以列级粒度精准记录至无外键表 `semantic_drift_issues`（`status IN ('incompatible', 'resolved')`，在 `WHERE status = 'incompatible'` 上建局部唯一索引防重复插行），绝不篡改只读历史快照，也不株连同表未用到变更列的健康指标：

- **三种统一入口**：
  1. **定时轻量批量巡检（`patrol_schema_drift`）**：仅查 `INFORMATION_SCHEMA.COLUMNS`（严禁扫描业务表任何数据行）批量计算已接入物理表结构指纹；指纹未变的表直接跳过，仅对指纹变动或表消失的表执行列级漂移分析；
  2. **手动同步联动**：执行表同步（`sync_tables(dry_run=False)`）时若识别到删列或物理类型变更，同步触发该表的线上漂移评估；
  3. **在线报错即时单表复核（`recheck_table_on_error`）**：当线上执行 SQL 捕获原生数据库 `Unknown column`（错误码 `1054` 或同类报错文本）或 `Table doesn't exist`（错误码 `1146` 或同类报错文本）时，当场对该单表拉取最新物理列并刷新漂移状态，堵死定时巡检空窗期。
- **不兼容变更判定口径**：
  - **标红（`incompatible`）**：整表消失（`table_missing`）、物理列被删除（`column_dropped`）、或列物理类型发生跨大类不兼容变更（`column_type_changed`，例如数值类 `int/bigint/decimal/float/double` ↔ 字符串类 `varchar/char/text/string` ↔ 日期时间类 `date/datetime/timestamp` ↔ 复杂/集合类 `array/map/struct/bitmap/hll/json`）；
  - **兼容不误报**：新增物理列、或同大类安全扩容（如 `varchar(50) → varchar(255)`、`int → bigint`、`decimal(18,2) → decimal(22,6)`、`float → double`）仅更新 `warehouse_table_states` 指纹与快照，MUST NOT 产生 `incompatible` 告警。
- **针对线上生效快照的列级精准追溯**：
  - 仅评估各模块当前线上生效的 `active_release` 快照（尚未发布的模块不误报）；
  - 针对发生 `table_missing` / `column_dropped` / `column_type_changed` 的具体表与列，通过 AST 与结构化字段精准定位实际依赖该列的资产：单表指标（路由 `dimensions`/`expression`/`filter`）、递归下游复合指标（含 `reference_sql` 列引用与子指标传递依赖）、关联边（`on` / `extra_condition`）、编码字典（`ValueAnchor`）及黄金案例（`verified_query.sql`）；
  - 同一张表上未引用该变更列的其他健康指标、关联边与黄金案例 MUST NOT 被标记为 `incompatible`。

#### Scenario: 删列仅标红依赖该列的指标与下游复合指标，同表健康指标不受株连
- **WHEN** 已发布模块 `realtime` 的 `v1` 快照包含引用 `cost_micros` 的单表指标 `ad_spend`、依赖 `ad_spend` 的复合指标 `roas`、以及仅引用 `clicks` 的健康指标 `clicks_cnt`，随后数仓删除 `cost_micros` 并触发定时巡检
- **THEN** `semantic_drift_issues` 为 `ad_spend` 与 `roas` 写入 `status="incompatible"` 记录并注明 `cost_micros` 被删，而 `clicks_cnt` 无任何漂移告警、保持健康可查

#### Scenario: 同大类安全扩容不触发漂移误报
- **WHEN** 数仓将 `ads_daily.clicks` 从 `int` 升级为 `bigint`、将 `country_name` 从 `varchar(50)` 扩为 `varchar(255)`，执行定时巡检
- **THEN** `warehouse_table_states` 刷新为新列快照与新指纹，`semantic_drift_issues` 不产生任何 `incompatible` 告警

#### Scenario: 线上捕获 1054 Unknown column 触发即时单表复核
- **WHEN** 定时巡检尚未运行，线上查询遇到错误码 `1054`（`Unknown column 'cost_micros'`），调用 `recheck_table_on_error("doris_main:tianji_bi.ads_daily", error_code=1054)`
- **THEN** 立即单表复核该表物理结构并落库 `semantic_drift_issues` 将依赖 `cost_micros` 的线上指标标红为 `incompatible`

#### Scenario: 重复定时巡检不产生重复告警行
- **WHEN** 某列被删后连续执行 3 次定时巡检
- **THEN** `semantic_drift_issues` 中同一 `(asset_type, asset_key, table_ref, column_name)` 仅保留 1 条 `status="incompatible"` 记录，不出现重复垃圾行

### Requirement: Automatic drift issue resolution on recovery or republish
系统 SHALL 支持漂移告警在恢复兼容后自动消解（将 `status` 更新为 `'resolved'` 并记录 `resolved_at`），严禁修改任何历史发布快照：

- **底层表结构恢复消解**：当后续定时巡检、手动同步或即时复核发现某张表上此前缺失或类型不兼容的物理列已恢复存在且与线上快照兼容时，自动将该表/列对应的活跃 `incompatible` 记录标为 `resolved`；
- **模块重新发布或切换生效版本消解**：当管理员修正口径并调用 `publish()` 生成新版本 `v2`（或 `rollback()` 切换生效指针）后，系统重新核对新 `active_release` 与当前已知物理列快照——不再引用漂移列的旧告警 MUST 自动标为 `resolved`；若回滚回仍引用已删列的旧版本，对应受影响资产仍保持/重新标为 `incompatible`。

#### Scenario: 数仓补回被删列后巡检自动解除标红
- **WHEN** `cost_micros` 被删导致 `ad_spend` 标红为 `incompatible`，随后 DBA 将 `cost_micros`（`bigint`）恢复并再次执行巡检
- **THEN** `semantic_drift_issues` 中 `ad_spend` 对应记录自动更新为 `status="resolved"` 且记录 `resolved_at`

#### Scenario: 管理员改公式重新发布 v2 后自动解除旧告警
- **WHEN** `ad_spend` 因依赖已删列 `old_cost` 被标红，管理员将其改为引用有效列 `cost_micros` 并发布 `v2`
- **THEN** `v1` 快照保持原样不变，`semantic_drift_issues` 中 `ad_spend` 关于 `old_cost` 的旧告警自动变为 `status="resolved"`
