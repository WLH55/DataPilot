# Spec Delta

## ADDED Requirements

### Requirement: Physical SQL data_type propagation into ColumnAsset and ReleasePackage
`ColumnAsset` SHALL 新增向后兼容的可选字段 `data_type: str | None = None` 用于记录底层数仓物理 SQL 类型。数仓同步生成新列草稿时 MUST 自动填充 `data_type`；`SemanticAssetStore.publish()` 在 `REPEATABLE READ` 事务内打包 `ReleasePackage` 时，MUST 读取绑定表对应的 `warehouse_table_states.columns_snapshot` 并为缺失 `data_type` 的列补齐物理 SQL 类型，使发布快照与下游 `GuardrailContext` 在 0 行查询时也能获得确定性物理列类型。

#### Scenario: Warehouse sync populates ColumnAsset.data_type for discovered columns
- **WHEN** 对包含 `stat_date DATE`、`project_id BIGINT`、`cost_micros BIGINT` 的数仓表执行表列同步
- **THEN** 生成的 `ColumnAsset` 草稿自动携带对应的 `data_type`（如 `"DATE"`、`"BIGINT"`）

#### Scenario: Publish enriches ReleasePackage from warehouse_table_states without breaking legacy columns
- **WHEN** 某模块内已有旧列未手动填 `data_type`，但 `warehouse_table_states.columns_snapshot` 已记录其物理类型，管理员执行 `publish()`
- **THEN** 生成的不可变 `ReleasePackage` 快照中该列自动带上物理 `data_type`；读取历史无 `data_type` 的旧发布快照时仍正常反序列化为 `None`
