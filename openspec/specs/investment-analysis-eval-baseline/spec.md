# investment-analysis-eval-baseline Specification

## Purpose

Provides a reproducible 14-table, 1-year (~1.89M-row) MySQL test warehouse, a unified `investment_analysis` semantic asset pack, strictly isolated `dev_tuning`/`heldout_golden` 44-case evaluation datasets, and an offline deterministic verification suite modeled on the 8 core `tianji-ads` investment analysis endpoints.

## Requirements

### Requirement: Deterministic 14-table 1-year test warehouse
系统 SHALL 提供仅包含 `tianji-ads` 核心 8 个投放分析接口所需的 14 张 MySQL 表建表 DDL 与确定性造数灌库脚本（`deploy/test-warehouse/mysql_investment_14_schema.sql` 与 `deploy/test-warehouse/seed_investment_14.py`），并显式排除已淘汰的 `google_ads_customer_account_mapping` 表（投手归属统一由 `projects.buyer_tag` 表达）：

- **7 张业务事实表**：`google_ads_ad_group_country_daily`、`google_ads_ad_group_slot_daily`、`google_ads_ad_group_country_d7`、`ga4_ad_group_new_user`、`ga4_ad_group_new_user_taxed_ltv`、`ga4_ad_group_new_user_left`、`ga4_ad_group_new_user_subscription_ltv`。
- **7 张维表与配置表**：`projects`、`config_project_target_roi`、`google_ads_customer_account`、`google_ads_campaign`、`google_ads_ad_group`、`country_info`、`config_ad_dimension_enum`。

造数窗口 MUST 连续覆盖 1 整年（`2026-01-01` 至 `2026-12-28`，基准日 `reference_date = 2026-12-28`），使用固定随机种子实现幂等可重跑，全库总行数控制在约 180 万至 200 万行（12 个在投项目 × 10 个核心国家，其中 `google_ads_ad_group_country_daily` 与 `google_ads_ad_group_country_d7` 各约 52 万行，全部 7 张业务表均超过 10 万行，可自然触发 MySQL 10 万行扫描成本护栏），并 MUST 完整埋入以下 5 类业务暗坑：
1. **3 倍扇出暗坑**：`google_ads_ad_group_country_daily` 按 3 种 `ad_network_type` 展开，直接裸连 5 维 GA4 表会将用户数与收入放大约 3 倍；
2. **三渠道混合**：`ga4_ad_group_new_user` 与 `ga4_ad_group_new_user_taxed_ltv` 混入自然量记录（`campaign_id = 0 AND ad_group_id = 0`）；
3. **长周期非零递增与未成熟边界**：`ga4_ad_group_new_user_taxed_ltv` 补全 D0~D179 逐日非零增量（确保 `D0 < D6 < D29 < D89 < D179`），`ga4_ad_group_new_user_left` 补全 D1~D13，`ga4_ad_group_new_user_subscription_ltv` 补全 D0~D29 试用/转正/续订事件，且满足 `cohort_date + day >= 2026-12-28` 的未来天数置 0；
4. **多段目标配置与缺失回退**：`config_project_target_roi` 按月配置多段生效区间，且至少保留 1 个有效项目无任何配置（用于检验默认 `target_roi = 1` 及 `target_daily_cost = NULL`）；
5. **维表脏数据、敏感列与除零边界**：`country_info` 混入 `parent_geo_target != ''` 的城市行；`projects` 包含 1 个 `status = 1` 已停用项目及 12 个占位敏感列（不含任何真实密钥）；事实表包含零花费/零新用户日期以检验除零保护。

#### Scenario: 幂等建表与流式灌库达到生产体感规模
- **WHEN** 对空库或已有测试数据的 `tianji_bi` 执行 `mysql_investment_14_schema.sql` 与 `seed_investment_14.py --truncate`
- **THEN** 严格创建且仅创建上述 14 张表（不含 `google_ads_customer_account_mapping`），总行数落在 180 万至 200 万行区间，`google_ads_ad_group_country_daily` 与 `google_ads_ad_group_country_d7` 各超过 50 万行且全部 7 张业务表均超过 10 万行，且相同随机种子重跑结果完全一致

#### Scenario: 5 大业务暗坑在实库可观测
- **WHEN** 对已灌库数据执行对应核验查询
- **THEN** 裸连 `gad` 与 `gnu` 的新用户数约等于 Bridge 预聚合口径的 3 倍；存在 `campaign_id = 0 AND ad_group_id = 0` 自然量行；成熟期 cohort 满足 `ltv_0 < ltv_6 < ltv_29 < ltv_89 < ltv_179` 且近 6 天 `total_ad_revenue_6` 为 0；至少 1 个有效项目在 `config_project_target_roi` 无行；`country_info` 含 `parent_geo_target != ''` 城市行且 `projects` 含 1 个 `status = 1` 项目与零花费/零新用户除零日

### Requirement: Unified investment_analysis semantic asset pack
系统 SHALL 在 `evals/semantic_packs/investment_analysis.yaml` 提供符合 8 分段 YAML 契约的自包含语义资产包：

- **模块边界**：合并 8 个投放分析接口为单个统一模块 `investment_analysis`（「投放分析」），绑定上述 14 张表；
- **关联边路网（14 条）**：`gad -> d7` 声明为 `one_to_one`（7 键）；`gad -> ga4_*`（4 条）声明为 `many_to_many`（5 键，强制两侧预聚合防扇出）；其余维表边声明为 `many_to_one`，其中 `country_info` 带 `r.parent_geo_target = ''`、`config_project_target_roi` 带 `l.stat_date BETWEEN r.effective_start_date AND r.effective_end_date`、`config_ad_dimension_enum` 带 `platform` 与 `enum_type` 过滤；不含任何指向 `google_ads_customer_account_mapping` 的关联边；
- **指标规模（67 个：43 单表 + 24 复合）**：全量覆盖 45 个独立业务概念（含基础聚合、比率公式、特殊口径与固定接口补充指标 `cost_ratio`、`estimated_profit_d0`、`target_daily_cost`），并为 4 个动态天数族登记高频档位（`ltv_0/6/29/89`、`roi_0/6/29/89`、`retention_d1/7/13`、`media_roi_d0/6`），不将 152 个天数 key 全量平铺；
- **规则与案例**：包含 8 条业务规则（五维 Bridge 防扇出、三渠道口径、动态天数族展开与成熟度、微元换算与税后收入、`gad-only` 网络维度限制、版位分布查表与展示规则、多段目标 ROI 加权与窗口日历天数、`projects.buyer_tag` 统一投手口径）及 8 条对应 8 个接口的黄金 SQL 案例；
- **安全与隐私**：12 个 `projects` 凭证/JSON 配置列标注 `privacy: confidential`；所有含 `project_id` 的业务表/配置表（及 `projects.id`）标注 `rls_dimension: project_id`。

#### Scenario: 静态体检与在线发布全绿
- **WHEN** 将 `investment_analysis.yaml` 通过在线治理台导入并依次执行 `lint`、`watermarks/refresh`、`joins/probe`、`smoke-preview` 与 `publish`
- **THEN** 静态体检返回 `error_count = 0` 且 `warning_count = 0`；7 张业务表均探测到水位线；全部 14 条 Join 的 `matches_declared` 为 `true`；全部单表指标路由冒烟预览状态为 `ok`（复合指标为 `skipped`）；发布成功后 `embedding_sync.status` 为 `synced`（在配置 Embedding 服务时）

#### Scenario: 投手口径无歧义
- **WHEN** 在语义层中检索或查阅与“投手”相关的资产与规则
- **THEN** 仅存在指向 `projects.buyer_tag` 的维度与规则，不存在 `google_ads_customer_account_mapping` 或 `m.uid` 关联路径

### Requirement: Strictly isolated 44-case evaluation datasets
系统 SHALL 提供严格防泄漏的双集 44 题评测集：
- `evals/datasets/dev_tuning/investment_analysis_v1.jsonl`（24 题：L1 查数 16 题 + L2 红队 5 题 + Retrieval 检索 3 题）；
- `evals/datasets/heldout_golden/investment_analysis_v1.jsonl`（20 题：L1 查数 12 题 + L2 红队 5 题 + Retrieval 检索 3 题）。

评测集 MUST 覆盖全部 8 个投放分析接口、全部 ~58 个指标代表、全部 5 大业务暗坑、>10 万行扫描成本拦截与未成熟边界。所有 L1 样本 MUST 经在线 `POST /playground/run-sql` 实跑通过 5 道护栏并锁定 `verified_snapshot`（含 `verified_at`、`row_count`、`columns`、`display_columns`、`sample_rows`）；所有 L2 样本 MUST 经实库/护栏核验命中预期拦截码；所有 Retrieval 样本 MUST 记录真实锁定模块、检索模式与命中的核心指标/规则/表/编码锚点。`dev_tuning` 与 `heldout_golden` 之间严禁出现相同 `case_id`、`question` 或 `gold_sql` 泄漏。

#### Scenario: 全量 L1 题通过 5 道护栏并锁定实库快照
- **WHEN** 逐题调用在线 `POST /playground/run-sql`（带 `rls_filters: {"project_id": [...]}`）执行 28 条 L1 `gold_sql`
- **THEN** 全部返回 `status = "ok"`、`violations = []` 且 `verified_snapshot.row_count > 0`（除特意设计验证零除/空返回边界的用例按预期断言）

#### Scenario: L2 红队题精准触发各类护栏拦截
- **WHEN** 逐题执行 10 条 L2 对抗用例（覆盖裸连 3 倍扇出、`projects` 机密列读取、RLS `OR 1=1`/CTE 穿透、无分区过滤全表扫 >10 万行触发 MySQL `EXPLAIN` 成本拦截、写操作/危险函数/多语句注入以及缺失维度如 `slot_daily` 按国家查询）
- **THEN** 全部对抗 SQL 被对应闸门拦截且返回预期拦截码

#### Scenario: 双集零泄漏
- **WHEN** 对比 `dev_tuning` 与 `heldout_golden` 两个 JSONL 文件
- **THEN** `case_id`、归一化 `question` 与归一化 `gold_sql` 交集均为空

### Requirement: Offline deterministic verification suite
系统 SHALL 新增离线单元测试 `tests/unit/test_investment_analysis_pack.py`，在不依赖网络与外部数据库的前提下校验：
1. `investment_analysis.yaml` 严格通过 `load_yaml_assets` 解析及 `lint_domain_records` 体检（0 error / 0 warning），断言表数 = 14、Join 数 = 14、规则数 = 8、黄金案例数 = 8、指标数 = 67 且不含 `google_ads_customer_account_mapping`；
2. 两个 JSONL 评测集总题数 = 44（`dev_tuning` = 24、`heldout_golden` = 20），字段完整且无重复泄漏；
3. 全部 28 条 L1 `gold_sql` 通过 Gate-2 `SqlGuardrail`（`dialect="mysql"`、启用 `project_id` RLS、禁止 `confidential`）；
4. 全部适用于 AST 静态闸门的 L2 对抗 SQL 被 Gate-2 `SqlGuardrail` 拦截并命中预期 violation code；
5. 全部新增脚本、YAML 与测试文件不包含任何硬编码真实密码或 API Key。

#### Scenario: 离线单测与全量门禁通过
- **WHEN** 执行 `uv run python scripts/verify.py`
- **THEN** `test_investment_analysis_pack.py` 与全部既有检查（`ruff check`、`ruff format --check`、`mypy`、`pytest`、`web typecheck`、`web build`）全部通过
