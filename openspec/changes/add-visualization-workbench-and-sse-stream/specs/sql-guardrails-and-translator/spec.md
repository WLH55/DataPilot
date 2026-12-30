# Spec Delta

## ADDED Requirements

### Requirement: Deterministic column value_type and semantic_role derivation
`ResultTranslator` 与 `DuckDbExecutor` MUST 复用同一套确定性推断逻辑填充 `ColumnDisplayMeta.value_type`（`temporal` / `numeric` / `categorical` / `boolean`）与 `semantic_role`（`temporal` / `dimension` / `measure` / `id`）：优先读取来自 Layer 1 `ColumnAsset.data_type` 的物理 SQL 类型并结合语义线索（分区列、`additivity`、官方指标、`has_value_anchors`、`rls_dimension`、`*_id` 命名）；仅当读取旧发布包缺失物理类型或面对衍生表达式时，再按 AST / Python 运行时值类型兜底推断。

#### Scenario: Zero-row query still derives accurate value_type and semantic_role from physical data_type
- **WHEN** SQL 查询 `stat_date`（`DATE` 分区列）、`project_id`（`BIGINT` RLS 列）与 `cost`（`DECIMAL` 可加指标）返回 0 行结果
- **THEN** `ColumnDisplayMeta` 仍准确标注 `stat_date` 为 `("temporal", "temporal")`、`project_id` 为 `("numeric", "id")`、`cost` 为 `("numeric", "measure")`

#### Scenario: Encoded integer column and DuckDB derived ratio derive non-misleading roles
- **WHEN** 查询返回带值锚点的整数列 `slot`（`INT`, `has_value_anchors=True`），或 DuckDB 计算衍生列 `b.rev / NULLIF(a.cost, 0) AS custom_roi`
- **THEN** `slot` 标注为 `semantic_role="dimension"`（防误作 Y 轴度量），`custom_roi` 标注为 `value_type="numeric"`、`semantic_role="measure"`、`additivity="non_additive"`

### Requirement: Canonical international standard unit formatting across backend, frontend, and semantic packs
前后端数据格式化器与出厂语义资产包 MUST 统一采用英文国际标准单位码，严禁在代码中硬编码中文单位别名分支：ISO 4217 货币码（`USD` 输出 `$`、`CNY` 输出 `¥` 等）、`%`/`percent`/`pct` 直接拼 `%`（不再 ×100）、`ratio_0_1` 先 ×100 再拼 `%`、`count`/`integer`/`int` 输出千分位整数，其余自定义单位原样挂于表头或坐标轴标题括号。投放测试语义包 `evals/semantic_packs/investment_analysis.yaml` MUST 同步清洗为国际标准单位码。

#### Scenario: Backend translator and frontend formatter produce identical display for standard units
- **WHEN** 分别使用后端 `format_cell_display` 与前端 `formatValue` 格式化 `USD=12345.67`、`CNY=88.5`、`%=44.68`、`ratio_0_1=0.4468`、`count=8900`
- **THEN** 两端一致输出 `"$12,345.67"`、`"¥88.50"`、`"44.68%"`、`"44.68%"` 与 `"8,900"`（不把 `%` 二次乘 100）

#### Scenario: Investment analysis semantic pack uses canonical international unit codes
- **WHEN** 校验 `evals/semantic_packs/investment_analysis.yaml` 中所有列与指标的 `unit` 字段
- **THEN** 不再出现中文货币或计数单位（如 `美元`、`次`、`人`），全部规范为国际标准码（如 `USD`、`%`、`count`）
