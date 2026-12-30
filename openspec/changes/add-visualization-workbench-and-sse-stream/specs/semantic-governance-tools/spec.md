# Spec Delta

## ADDED Requirements

### Requirement: Pre-publish warning for non-standard Chinese unit labels
发布前 4 项静态体检（`lint_domain_records`）SHALL 在 `privacy_and_unit` 分类下对启用态字段与指标的非标准中文 `unit` 发出 `warning` 级别提醒（`code="nonstandard_unit_label"`），指出对应国际标准码建议（如 `美元`→`USD`、`人民币`→`CNY`、`百分比`→`'%'`/`ratio_0_1`、`次`/`人`→`count`），且仅提醒不阻断发布。

#### Scenario: Chinese unit labels emit non-blocking warning with standard code hint
- **WHEN** 待发布模块中的字段或指标配置了中文 `unit`（如 `美元`、`人民币`、`百分比`、`次` 或 `微元`）
- **THEN** 静态体检返回 `ok=True`（`has_errors=False`），并在 `warnings` 中输出 `nonstandard_unit_label` 提示与英文标准码建议

#### Scenario: Canonical English unit codes emit zero nonstandard unit warnings
- **WHEN** 待发布模块中的字段与指标均使用英文国际标准码（如 `USD`、`CNY`、`%`、`ratio_0_1`、`count`、`multiplier`）
- **THEN** 静态体检不产生任何 `nonstandard_unit_label` 警告
