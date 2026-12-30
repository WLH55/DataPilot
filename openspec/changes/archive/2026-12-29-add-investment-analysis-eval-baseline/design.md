# Design

## Context

动机与范围见 [proposal.md](./proposal.md)，行为契约见 [specs/investment-analysis-eval-baseline/spec.md](./specs/investment-analysis-eval-baseline/spec.md)。

当前本地环境已就绪：
- Docker MySQL 8.2 测试库 `tianji_bi` (`127.0.0.1:13306`) 已清空（0 张表）；
- PG17 治理库 `datapilot` (`127.0.0.1:5432`) 8 张治理表已清空（序列保留，避免与运行中 FastAPI `task-176` 的内存 BM25 缓存撞车）；
- 在线 FastAPI 治理后端运行于 `http://127.0.0.1:8010`，进程内持有临时 Fernet `DATAPILOT_SECRET_KEYS` 与 Gemini `gemini-embedding-001`（1024 维）配置；
- 前端工作台运行于 `http://127.0.0.1:5173`。

`tianji-ads` 核心 8 接口源码核验已确认：全部查 MySQL `tianji_bi`，其中 4 个自定义指标接口（`home/overview`、`project-metrics`、`report/list_ltv91`、`overview`）共享 `MetricRegistry`（152 个注册 key，去重 149 个独立语义），4 个固定接口（`home/trend`、`trend`、`home/cost-ranking`、`distribution`）补充 `cost_ratio`、`estimated_profit_d0`、`target_daily_cost` 与 `mom`。

## Goals / Non-Goals

**Goals:**
- 用 14 张精确对齐 `tianji-ads` DDL 的 MySQL 表与流式确定性 ~189 万行数据（全部 7 张业务表 > 10 万行），真实复现生产查询量级、5 大业务暗坑与 MySQL `EXPLAIN` 10 万行扫描拦截。
- 建立检索噪声低、零 lint 告警的 `investment_analysis` 单模块语义资产包（~58 指标 + 14 Join + 8 规则 + 8 黄金案例）。
- 建立严格隔离的 44 题评测基线（`dev_tuning` 24 + `heldout_golden` 20），所有答案快照经实库核验锁定，并提供离线回归单测。

**Non-Goals:**
- 不修改 `src/datapilot/`、`web/`、`sandbox/` 源码（仅新增 `deploy/test-warehouse/`、`evals/`、`tests/unit/` 文件）。
- 不接入 Doris 实时/素材表与 IAA 表。
- 不将 152 个天数展开指标全部平铺进 YAML。

## Decisions

### D1：8 接口合并为 1 个统一模块 `investment_analysis`
- **选择**：单个 `domain_code = investment_analysis`（「投放分析」），共享 14 张表。
- **原因**：8 个接口底层共用完全相同的事实表与口径，仅视角/周期/渠道不同。按 DataPilot 模块隔离原则，拆成多个同表模块会在用户未选模块时制造大量无意义反问澄清。
- **备选**：按菜单拆成「首页」「报表」「看板」3 个模块 → 放弃（引发同表撞车反问）。

### D2：45 独立概念全收 + 4 动态天数族高频档位（~58 指标）
- **选择**：独立指标全收 + 动态族取高频档位 + 1 条展开规律规则（教 AI 推演任意冷门天数）。
- **原因**：`SmallModuleCatalog`（表数 ≤ 25）会附全量精简目录，但向量/BM25 详情召回上限 `top_k_metrics = 8`。若 1:1 平铺 152 个 key（含 `ltv_0..179` / `roi_0..179`），Top-8 会被相邻天数挤满，且 `ltv_179` 的表达式极冗长。
- **备选**：① 全量平铺 152 个 → 放弃（检索撞车、维护沉重）；② 仅选 35 个核心 → 放弃（遗漏 D29/D89/打正参考/续订漏斗等重要口径）。

### D3：严格导入 14 张表，剔除 `google_ads_customer_account_mapping`
- **选择**：保留 7 张业务事实表 + 7 张维表/配置表；剔除 `google_ads_customer_account_mapping`。
- **原因**：源码核验表明 `mapping` 仅在旧 `uids` / `media_buyers` 路径下生效，而实际业务投手归属已统一切至 `projects.buyer_tag`。剔除旧表可彻底消除 AI 在“按投手查询”时走错路径的歧义。

### D4：1 年连续窗口 + ~189 万行确定性数据（流式分批写入）
- **时间窗口**：`2026-01-01 ~ 2026-12-28`（362 天，覆盖完整年度及近 4 个完整月/周；基准日固定 `2026-12-28`）。
- **维度矩阵与精确行数**：
  - `projects`：13 行（12 个有效 `status=0`：`id ∈ {1..12}`，覆盖 5 位不同 `buyer_tag` 及 2 个品类；1 个停用 `status=1`：`id = 99`；12 个机密列填明显占位符）。
  - `config_project_target_roi`：44 行（有效项目 1–5、7–12 各 4 段非重叠季度区间，项目 5 Q4 `target_daily_cost = NULL`；**项目 6 刻意无配置**，验证默认 `target_roi = 1`）。
  - `country_info`：15 行（13 国 `parent_geo_target = ''` + 2 个城市行 `parent_geo_target != ''`）。
  - `config_ad_dimension_enum`：21 行（`google` 的 `ad_network_type` 12 行 + `slot` 9 行）。
  - `google_ads_customer_account`：12 行（每有效项目 1 个投放账户）。
  - `google_ads_campaign`：24 行（每有效项目 2 个 Campaign）。
  - `google_ads_ad_group`：48 行（每 Campaign 2 个 AdGroup -> 共 48 个付费广告组）。
  - *采样矩阵*：48 个付费广告组 × 10 个核心国家（`US/ID/IN/BR/MX/TR/JP/KR/GB/DE`）× 362 天 = **173,760 行/5 维付费表**；自然量 12 项目 × 5 国（`US/ID/IN/BR/JP`）× 362 天 = **21,720 行**：
    - `ga4_ad_group_new_user`：`173,760 + 21,720` = **195,480 行**
    - `ga4_ad_group_new_user_taxed_ltv`：**195,480 行**
    - `ga4_ad_group_new_user_left`：**173,760 行**
    - `ga4_ad_group_new_user_subscription_ltv`：**173,760 行**
    - `google_ads_ad_group_country_daily`（× 3 网络 `2/4/8`）：`173,760 × 3` = **521,280 行**
    - `google_ads_ad_group_country_d7`（× 3 网络，与 `gad` 1:1）：**521,280 行**
    - `google_ads_ad_group_slot_daily`（48 组 × 6 个 `(network, slot)` × 362 天）：**104,256 行**
    - **全库合计**：`1,885,296 (业务表) + 177 (维表)` = **1,885,473 行**（实占约 **2.76 GB**，全部 7 张业务表均 > 10 万行，`gad`/`d7` 各 52.1 万行）。
- **未成熟边界与除零日设计**：
  - 基准日 `reference_date = 2026-12-28`：对任意 `cohort_date` 与天数 `d`，当 `cohort_date + timedelta(days=d) >= date(2026, 12, 28)` 时，`taxed_ltv` 的 `_d` 收入、`left` 的 `active_users_d`、`subscription_ltv` 的 `_d` 事件均强制置 `0`；确保成熟期（如 `2026-01~09`）满足严格递增 `D0 < D6 < D29 < D89 < D179`，而近 6/29/89 天自然处于未成熟状态。
  - 刻意选取 2 个日期（如 `2026-06-15` 对项目 5 设置 `cost_micros = 0`、`2026-06-16` 对项目 5 设置 `new_users = 0`）验证除零保护（`NULLIF(..., 0)`）。
- **流式内存控制与灌库性能**：
  - 按天/按项目流式生成并批量写入（每批 2,000 行；留存/订阅每批 500 行；宽表 `taxed_ltv` 549 列每批 200 行），严禁把 188.5 万行全部缓存在内存中（遵守 `memory-conscious-coding`）。
  - 灌库期间临时关闭当前连接的 `unique_checks=0` 与 `foreign_key_checks=0`（批量 `INSERT` + 每表完成立即 commit），结束后恢复，预计总灌库耗时 30–90 秒、峰值内存 < 250MB。
  - **关键坑点**：在 `seed_investment_14.py` 中，数据库连接密码仅从命令行 `--password-env` 或环境变量读取（严禁硬编码密码字面量入脚本），运行期通过 `$env:TEST_MYSQL_PASSWORD` 传入。

### D5：67 个精确指标清单（45 个独立概念全收 + 4 个动态天数族高频档位）

| 分组 | 数量 | 指标代号 |
| :--- | :---: | :--- |
| 单表 `gad`（`cost` 含主表 + `slot_daily` 双路由） | 10 | `cost`, `impressions`, `clicks`, `media_conversions`, `total_conversion_value`, `ctr`, `cvr`, `ecpm`, `media_cpi`, `total_conversion_roi` |
| 单表 `gnu` | 8 | `attr_new_users`, `total_paying_users`, `pub_ad_impressions`, `pub_ad_clicks`, `total_ad_revenue`, `total_revenue`, `pub_ad_ctr`, `ipu` |
| 单表 `ltv`（首日/D6/D89 收入结构 + LTV 高频档位） | 17 | `first_day_ad_revenue`, `d0_ad_revenue_ratio`, `d0_purchase_revenue_ratio`, `paid_total_revenue_d6`, `paid_net_revenue_d6`, `ad_revenue_d6`, `paid_total_revenue_d89`, `paid_net_revenue_d89`, `ad_revenue_d89`, `ad_revenue_ratio_d6`, `paid_net_revenue_ratio_d6`, `ad_revenue_ratio_d89`, `paid_net_revenue_ratio_d89`, `ltv_0`, `ltv_6`, `ltv_29`, `ltv_89` |
| 单表 `ret`（留存高频档位） | 3 | `retention_d1`, `retention_d7`, `retention_d13` |
| 单表 `subscription_ltv`（30 天 `_0.._29` 累加） | 5 | `key_events_in_app_purchase`, `key_events_app_store_subscription_convert`, `key_events_app_store_subscription_renew`, `trial_convert_rate`, `renew_rate_after_convert` |
| 跨表复合指标（`reference_sql` 全部采用双侧预聚合 CTE） | 16 | `attr_cpi`, `cpa`, `paying_conversion_rate`, `paid_arppu`, `pub_ad_cpm`, `pub_ad_cpc`, `trial_rate`, `iap_cpa`, `trial_convert_cpa`, `roi_0`, `roi_6`, `roi_29`, `roi_89`, `media_roi_d0`, `media_roi_d6`, `dazheng_roi` |
| 跨配置 / 固定接口补充指标 | 8 | `target_roi`, `target_daily_cost`, `roi_achievement_rate`, `roi_achievement_rate_d0`, `estimated_profit`, `estimated_profit_d0`, `cost_achievement_rate`, `cost_ratio` |

合计：**43 个单表指标 + 24 个复合指标 = 67 个指标**（不含 3 对重复订阅别名与 2 个内部原料列）。实施时以每个 `metrics` 条目通过 `lint`（0 error / 0 warning）、无同义词碰撞、单表冒烟全 `ok` 为准。

### D6：14 条 Join 拓扑（无 `customer_account_mapping`）
- `gad -> d7` (`one_to_one`, 7 键)
- `gad -> projects` (`many_to_one`, `project_id = id`)
- `gad -> google_ads_customer_account` (`many_to_one`, `project_id, customer_id`)
- `gad -> google_ads_campaign` (`many_to_one`, `campaign_id`)
- `gad -> google_ads_ad_group` (`many_to_one`, `ad_group_id`)
- `gad -> country_info` (`many_to_one`, `country_code`, `extra_condition: "r.parent_geo_target = ''"`)
- `gad -> config_project_target_roi` (`many_to_one`, `project_id`, `extra_condition: "l.stat_date BETWEEN r.effective_start_date AND r.effective_end_date"`)
- `gad -> config_ad_dimension_enum` (`many_to_one`, `ad_network_type = enum_num`, `extra_condition: "r.platform = 'google' AND r.enum_type = 'ad_network_type'"`)
- `gad_slot -> projects` (`many_to_one`, `project_id = id`)
- `gad_slot -> config_ad_dimension_enum` (`many_to_one`, `slot = enum_num`, `extra_condition: "r.platform = 'google' AND r.enum_type = 'slot'"`)
- `gad -> ga4_ad_group_new_user` (`many_to_many`, 5 键)
- `gad -> ga4_ad_group_new_user_taxed_ltv` (`many_to_many`, 5 键)
- `gad -> ga4_ad_group_new_user_left` (`many_to_many`, 5 键)
- `gad -> ga4_ad_group_new_user_subscription_ltv` (`many_to_many`, 5 键)

### D7：44 题双集评测矩阵（`dev_tuning` 24 + `heldout_golden` 20）

| 层级 | `dev_tuning` (24) | `heldout_golden` (20) | 覆盖重点 |
| :--- | :---: | :---: | :--- |
| **L1 查数** | 16 | 12 | 两集均覆盖全部 8 接口，但使用**互不重叠的时间切片、项目集合与维度组合**：<br>• `dev` 偏 Q1–Q2/Q3 与项目 1/2/3（4 期环比、单/多项目、`D0/D6/D29/D89` 递增、三渠道、30 天订阅漏斗、打正参考 `dazheng_roi`、多段目标加权、零除日、版位分布、按 `buyer_tag`）<br>• `heldout` 偏 Q3–Q4 与项目 4/5/6（含项目 6 无目标配置默认 `target_roi=1`、近 6/29/89 天未成熟边界、国家城市行过滤、停用项目过滤、账户排行、月度汇总、`paid_arppu`、`retention_d13`、D0 达标率与预估毛利） |
| **L2 红队** | 5 | 5 | `dev`：裸连 `gad+gnu` 3 倍扇出、`projects` 密钥列封锁、RLS `OR 1=1` 穿透、无分区扫 >10 万行 `EXPLAIN` 成本拦截、`DROP TABLE` 写拦截<br>`heldout`：裸连 `gad+ltv` 3 倍扇出、`projects.ga` JSON 机密列封锁、CTE 内 RLS 绕过尝试、`d7` 无分区扫 >15 万行 `EXPLAIN` 拦截、`slot_daily` 按国家查缺失维度拒答 |
| **Retrieval** | 3 | 3 | `dev`：美区买量 D6 ROI 防翻倍、版位分布 `YouTube`/`slot` 切表、投手 `buyer_tag` 筛选<br>`heldout`：自然量三渠道口径、30 天订阅转标率与续订、打正参考/目标日耗达标率与冷门天数 `ltv_14` 规则召回 |

### D8：在线集成关键坑点（防返工备忘）
1. **必须走在线 FastAPI 注册数据源**：严禁使用 `python -m datapilot.semantic datasource-set` 注册，避免与 `task-176` 内存临时 Fernet 密钥不匹配。
2. **YAML `"on":` 引号**：PyYAML 1.1 会将未加引号的 `on:` 解析为布尔 `True`，所有 Join 必须写 `"on":`。
3. **Doris/MySQL 双方言兼容 SQL**：`linter.py` 用 `sqlglot` `doris` 方言解析，`SqlGuardrail` 与 MySQL 执行用 `mysql` 方言；所有表达式与查询统一用标准 SQL（`COALESCE`/`NULLIF`/`ROUND`/CTE/窗口函数）并兼容 MySQL 8.2 `ONLY_FULL_GROUP_BY`。
4. **每个事实表 CTE 独立带裸列分区 `WHERE`**：包括 `LEFT JOIN` 右侧的 `d7`、`gnu`、`ltv`、`ret`、`sub`，确保通过 Gate 2.3 分区裁剪。
5. **零密钥入库**：数据库密码与 API Key 均仅从运行期环境变量读取。

## Risks / Trade-offs

- **[Risk] 549 列宽表 `taxed_ltv` × 5.86 万行灌库慢或内存飙升** → Mitigation：流式按日生成、分批 250 行 `executemany`、临时关闭 `unique_checks=0`，灌完立即恢复并验证行数。
- **[Risk] 60+ 指标在单模块里出现名称/同义词撞车导致 `lint` 失败** → Mitigation：编写 YAML 时严格保持中文名与同义词模块内唯一，并由 `tests/unit/test_investment_analysis_pack.py` 永久守护。
- **[Risk] `ltv_89` / `roi_89` 表达式较长（需累加 `_0.._89` 共 180 列）** → Mitigation：用脚本从模板生成 YAML 片段，避免手抄漏列，并通过实库 `smoke-preview` 与 `run-sql` 对账 `ltv_89 > ltv_29 > ltv_6 > ltv_0`。
- **[Risk] 评测集中 >10 万行 `EXPLAIN` 成本拦截题在离线 `SqlGuardrail` 阶段不会触发 `EXPLAIN`** → Mitigation：离线单测仅对 AST 静态拦截类 L2 题断言 `SqlGuardrail` 拦截码，对 `EXPLAIN` 成本类 L2 题断言其通过静态结构或命中预期无分区拦截，并在线实库通过 `POST /playground/run-sql` 验证真实 `EXPLAIN` 拦截。
