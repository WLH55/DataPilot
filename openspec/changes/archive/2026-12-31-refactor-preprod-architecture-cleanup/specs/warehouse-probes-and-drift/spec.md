# Spec Delta

## REMOVED Requirements

### Requirement: Three-in-one schema drift detection and column-level incompatible isolation
**Reason**: The online `recheck_table_on_error` method was never wired into `ServiceAgentPorts` or Playground; per pre-production minimal-code discipline, remove the un-wired island and define the clean two-entry drift detector (batch patrol + manual sync).
**Migration**: Rely on scheduled `patrol_schema_drift` and `sync_tables(dry_run=False)` for drift detection; implement end-to-end runtime SQL-error recheck in a dedicated future change when prioritized.

## ADDED Requirements

### Requirement: Two-entry schema drift detection and column-level incompatible isolation
系统 SHALL 提供定时批量巡检（`patrol_schema_drift`，仅查 `INFORMATION_SCHEMA.COLUMNS` 比对结构指纹）与手动同步联动（`sync_tables(dry_run=False)`）两类已接线结构漂移检测入口，移除未接线的 `recheck_table_on_error`。检测到整表消失、删列或跨大类类型变更时，按列级依赖将受影响的线上 `active_release` 资产记入无外键表 `semantic_drift_issues`（`status IN ('incompatible', 'resolved')`，局部唯一索引防重复），不篡改只读快照、不误报新增列或同大类扩容、不株连同表健康指标。

#### Scenario: 删列仅标红依赖该列的指标与下游复合指标，同表健康指标不受株连
- **WHEN** 已发布模块 `realtime` 的 `v1` 快照包含引用 `cost_micros` 的单表指标 `ad_spend`、依赖 `ad_spend` 的复合指标 `roas`、以及仅引用 `clicks` 的健康指标 `clicks_cnt`，随后数仓删除 `cost_micros` 并触发定时巡检
- **THEN** `semantic_drift_issues` 为 `ad_spend` 与 `roas` 写入 `status="incompatible"` 记录并注明 `cost_micros` 被删，而 `clicks_cnt` 无任何漂移告警、保持健康可查

#### Scenario: 同大类安全扩容不触发漂移误报
- **WHEN** 数仓将 `ads_daily.clicks` 从 `int` 升级为 `bigint`、将 `country_name` 从 `varchar(50)` 扩为 `varchar(255)`，执行定时巡检
- **THEN** `warehouse_table_states` 刷新为新列快照与新指纹，`semantic_drift_issues` 不产生任何 `incompatible` 告警

#### Scenario: 重复定时巡检不产生重复告警行
- **WHEN** 某列被删后连续执行 3 次定时巡检
- **THEN** `semantic_drift_issues` 中同一 `(asset_type, asset_key, table_ref, column_name)` 仅保留 1 条 `status="incompatible"` 记录，不出现重复垃圾行
