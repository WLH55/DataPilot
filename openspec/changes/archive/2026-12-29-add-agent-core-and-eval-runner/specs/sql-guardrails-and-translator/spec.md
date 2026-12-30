# Spec Delta

## MODIFIED Requirements

### Requirement: Gate 3 — Post-execution masking, deterministic Chinese front-of-house translator, freshness notices, and empty-result suggestions
系统 SHALL 对数仓返回的查询结果执行确定性后置处理并输出结构化 `GuardedQueryResult`：
- **脱敏列原地打码**：所有血缘涉及 `privacy == "masked"` 列的输出值（即使经过别名重命名或字符串函数包装）MUST 在进入结果前原地打码（手机号/长数字保留前 3 后 4 如 `138****5678`、邮箱保留首字符与域名如 `a***@xx.com`、普通短文本保留首尾打星），`rows` 与 `display_rows` 均严禁出现原始明文；
- **双轨输出与三层列说明书**：同时产出 `rows`（脱敏后原始精确值，供图表与二次计算）与 `display_rows`（结合极简编码字典与 `unit` 规则的中文格式化展示值，供表格与 AI 直接引用），并按「① 官方指标代号 → ② AST 原物理列回溯 → ③ 临时探索衍生列」三层顺序为每列产出 `ColumnDisplayMeta`（中文展示名、单位、来源、单列绿/黄标、`additivity` 三态可加性）；通用行业英文缩写（如 `ROAS`、`CTR`、`CPI`、`CPC`、`LTV`、`CPM`）作为探索衍生列时 MUST 直接放行并打黄标，严禁报错拦截；
- **`additivity` 四层确定性透传**：`ColumnDisplayMeta.additivity` MUST 按「① 官方指标 `metric.additivity` → ② 物理列 `col_asset.additivity` → ③ SQL AST 表达式静态推断（除法 `/`、`AVG()`、`COUNT(DISTINCT)` 标 `non_additive`；纯 `SUM(additive)` 或 `COUNT(*)` 标 `additive`；穿透 `ROUND`/`COALESCE`/CTE/`UNION` 保守合并）→ ④ 无法静态判定的复杂表达式保守标 `None`」顺序填充，严禁靠猜测列名决定可加性；
- **全局绿/黄双标**：无探索连表且无探索衍生列时整体 `lane = "green"`，否则整体 `lane = "yellow"` 并汇总 `yellow_reasons`；
- **水位线与回溯稳定期提醒**：依据 SQL 查询日期范围对照涉及表的 `watermark_date` 与 `lookback_days`，自动生成 `freshness_notices`（查询超水位线或落入回溯稳定期）；
- **0 行结果拼写建议**：当 `rows` 为空时，基于 SQL `WHERE` 中的字符串字面量条件与对应列的 `ValueAnchorAsset` 编码/俗称字典，使用标准库 `difflib` 输出 `empty_result_suggestions`。

#### Scenario: masked 列即使重命名或包裹函数也绝不泄露明文
- **WHEN** SQL 查询 `contact_phone AS tel` 与 `LOWER(contact_email) AS email_l`，底层原始值为 `"13812345678"` 与 `"Alice@Example.com"`
- **THEN** `rows` 与 `display_rows` 中对应值均已被掩码为 `"138****5678"` 与 `"a***@example.com"`，结果对象任何位置均不出现原始明文

#### Scenario: 双轨输出三层翻译并松绑英文缩写
- **WHEN** 查询返回官方指标 `ad_spend`（`unit="USD"`, 值 `1234.5678`）、`ctr`（`unit="ratio_0_1"`, 值 `0.0256`）、别名化物理列 `asset_type AS tp`（值 `2`，编码 `2=视频`）及探索衍生列 `SUM(cost)/SUM(clicks) AS CPC`（值 `0.45`）
- **THEN** `rows` 保留精确原始值 `1234.5678` / `0.0256` / `2` / `0.45`；`display_rows` 输出 `"$1,234.57"` / `"2.56%"` / `"视频"` / `"0.45"`；`columns` 将前三列标为 `green`、将 `CPC` 标为 `yellow` 且放行不拦截，整单 `lane = "yellow"`

#### Scenario: ColumnDisplayMeta 按四层确定性链条填充 additivity
- **WHEN** SQL 投影同时包含：（1）官方指标 `roi_6`（`additivity="non_additive"`）；（2）原表物理列 `dau`（`additivity="semi_additive"`）；（3）临时除法衍生列 `SUM(clicks) * 100.0 / NULLIF(SUM(impressions), 0) AS custom_ctr`；（4）纯聚合衍生列 `COUNT(*) AS row_cnt`；（5）复杂窗口表达式 `LAG(cost) OVER (ORDER BY stat_date) AS prev_cost`
- **THEN** 对应 `ColumnDisplayMeta.additivity` 依次为 `"non_additive"`、`"semi_additive"`、`"non_additive"`、`"additive"` 与 `None`

#### Scenario: 查询超水位线或落入回溯期生成提醒角标
- **WHEN** 表 `ads_daily` 的 `watermark_date = "2026-12-26"`、`lookback_days = 7`，查询条件为 `stat_date BETWEEN '2026-12-24' AND '2026-12-27'`
- **THEN** `freshness_notices` 同时包含“晚于最新完整数据日期 `2026-12-26`”与“落入 `7` 天回溯稳定期”两条结构化提醒

#### Scenario: 0 行结果触发 difflib 编码词典拼写建议
- **WHEN** 查询条件写 `WHERE country_code = 'USA'` 且返回 0 行，`country_code` 已登记编码 `raw_value='US', label='美国', synonyms=['美区']`
- **THEN** `empty_result_suggestions` 提示相近已登记编码 `'US'`（美国）
