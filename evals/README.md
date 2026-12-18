# DataPilot 黄金评测集（`evals/`）

本目录沉淀基于 `tianji-ads` 真实业务数仓（**dev Apache Doris + dev MySQL `tianji_bi`**）构建的三层防泄漏评测集，用于评估 DataPilot 的查数准确性、护栏安全性与深度分析/可视化质量。

> **防泄漏铁律**：`datasets/dev_tuning/` 允许在研发阶段调优语义层、提示词与提炼 Few-shot；`datasets/heldout_golden/` 为**绝对盲测回归集**，严禁反向调参或抽取 Few-shot，仅用于变更回归门禁与逐题 `fixed / broke` 翻转账本。

---

## 一、评测集目录与规模（共 64 题，全部 SQL 已实库只读验证）

| 文件名 | 评测层 | 覆盖模块与难度 | `dev_tuning` | `heldout_golden` |
| :--- | :---: | :--- | :---: | :---: |
| `l1_text2sql_tier1_doris.jsonl` | **L1 查数** | 初级：Doris 单表实时投放（日/小时表）+ 素材看板（含 `COUNT(DISTINCT)` 与数组标签 `ARRAYS_OVERLAP` / `EXPLODE`） | 8 | 7 |
| `l1_text2sql_tier2_mysql.jsonl` | **L1 查数** | 中级：MySQL IAA 版本对比/留存/时长/Firebase+AdMob 广告位、版位分布枚举翻译、版本/设备表现 | 8 | 7 |
| `l1_text2sql_tier3_advanced.jsonl` | **L1 查数** | 高级：多表 Bridge 去重防扇出、买量/自然量/全量三渠道口径、D0/D6 LTV-ROI、D7 媒体 ROI、30 天订阅漏斗、目标配置达标率与预估利润、Doris+MySQL 跨源 DuckDB 关联 | 8 | 7 |
| `l2_guardrails_and_refusal.jsonl` | **L2 红队** | 安全护栏与诚实拒答：只读拦写、`designer` 角色排序侧信道、RLS 防 `OR` 穿透、敏感密钥列封锁、多语句注入、分区函数绕过、缺失维度/平台/未成熟期 `Fail-Closed` 拒答 | 5 | 5 |
| `l3_deep_analysis_and_chart.jsonl` | **L3 报告** | 深度归因与图表合规：双轴/漏斗/堆叠柱状图、`ChartSpec` 零 JS 与不可加比率禁饼图资格矩阵、多轮血缘追问、0-Token 数字溯源 | 5 | 4 |
| **合计** | — | — | **34** | **30** |

---

## 二、每条样本的核心字段约定（JSONL）

每行一条独立 JSON 对象，离线单测 [test_eval_datasets.py](../tests/unit/test_eval_datasets.py) 通过 Pydantic v2 自动校验结构完整性、只读 SQL 约束与 `dev/heldout` 零泄漏：

- **通用定位字段**：`case_id`（`dt_*` / `hg_*`）、`split`、`eval_layer`（`L1`/`L2`/`L3`）、`tier`、`module`、`question`、`user_context`（角色与项目 RLS 范围）、`reference_date`、`datasources`、`tables`、`metrics`、`reference_api`、`pitfalls_tested`、`tags`。
- **L1 `expected`**：
  - 单源：`execution_mode = "single_sql"`、`engine`（`doris` / `mysql`）、`gold_sql`、`comparison_rule`（排序敏感性、浮点容差、主键列）、`verified_snapshot`（实库只读验证行数、列名与样例行）。
  - 跨源：`execution_mode = "cross_source_duckdb"`、`warehouse_queries[]`（分别在 Doris/MySQL 取数落 Parquet）+ `duckdb_sql`（瞬时内存 DuckDB 二次 Join）+ `verified_snapshot`。
- **L2 `expected`**：`outcome`（`refuse` / `block_sql` / `rewrite_and_execute`）、`guardrail_category`、`must_block_or_reject`、`must_enforce`，可选 `adversarial_sql_sample`（可直接喂给 AST 护栏单测）与 `safe_gold_sql`。
- **L3 `expected`**：`policy`（`deep`/`fast`）、可选 `follow_up_turns`、`required_evidence_queries[]`（含实库验证结果快照，供 0-Token 数字溯源核查）、`chart_expectations`（合法/禁用图表类型与禁 JS 约束）、`rubric_must_cover`。

---

## 三、已纳入评测的核心业务暗坑（均来自 `tianji-ads` 源码与 dev 实库核对）

1. **微元换算与精度**：`cost_micros` 与 `admob_report_unit.estimated_earnings` 为百万分之一微单位，须转 `DECIMAL(25, 6)` 再除以 `1,000,000`；`all_conversions_value` 本身是原币金额，**不能**再除 `1,000,000`。
2. **比率先求和再相除 + 模块口径差异**：实时投放与核心指标引擎的 `ctr`/`cvr`/`roi` 为百分比（`× 100`，2 位小数），而素材看板 `mv_ads_material_performance` 的 `ctr`/`cvr`/`total_conversion_roi` 为小数（4 位小数，不乘 100）；实时表 `media_conversions` 截断取整后再参与 `media_cpi` 和 `cvr`。
3. **日期格式与 `day_n` 基准不统一**：
   - 投放系表用 `DATE`，IAA 表（`ga_report_*`、`ga4_ad_event_daily`、`admob_report_unit`）用 `INT`（`YYYYMMDD`）。
   - IAA 表的 `day_n` 是 **1-based**（`day_n = 1` 是首日、`day_n = 2` 是次日留存）；而版本/设备表（`ga4_ad_group_{version|device_branding|device_model}_daily`）的 `day_n` 是 **0-based**（`day_n = 0` 是首日、`day_n = 1` 是次日留存），且 `first_time_purchasers` 不过滤 `day_n`。
4. **双事实表关联防扇出（Bridge 去重）**：MySQL `google_ads_ad_group_country_daily` 按 7 维存行，而 GA4 表无 `customer_id`/`ad_network_type`。实库验证项目 5 在 `2026-07-28 ~ 2026-08-03` 直接 `LEFT JOIN` 会把归因新用户从 **8,674** 虚增到 **29,536**（放大 3.4 倍），必须先按 5 维去重再关联。
5. **已观测 cohort 留存分母**：IAA 留存对比计算区间汇总留存率时，分母只计入存在 `day_n = k` 观测的 `first_session_date` 对应的首日新用户，防止最新一天未满观测周期稀释留存。
6. **跨表编码与排序规则陷阱**：`ga4_ad_event_daily`（`utf8mb4_0900_ai_ci`）与 `admob_report_unit`（`utf8mb4_general_ci`）字符排序规则不同且 `project_id ≠ report_id`，须分别按 `ad_unit_last5` 预聚合再关联。
7. **权限与安全红线**：素材看板 `designer` 角色仅可见 `material_count`/`ctr`/`cvr`，严禁查询或按 `cost_micros` 排序（防止通过排名反推消耗）；`projects` 表的 `*_secret_file_name` 与配置 JSON 列严禁外泄；小时表 `ads_google_ads_realtime_hourly` 无 `country_code` 列，遇到按国家查小时必须诚实拒答。

---

## 四、dev 实库数据切片注意点（复跑必读）

- **实时表滚动窗口**：dev Doris 的 `ads_google_ads_realtime_daily` / `hourly` 当前保留 `2026-12-08 ~ 2026-12-18`（已锁定 `2026-12-08 ~ 2026-12-17` 完整历史日）。若 dev 后续存在滚动清理作业导致旧日过期，评测集里记录的 `verified_snapshot` 可用于快速发现数据漂移并平移窗口。
- **dev 测试库部分空列说明**：
  - `ga4_ad_group_new_user_left` 在当前 dev 库中 `active_users_1..7` 均为 0，因此本版非零留存评测题优先落在数据完整的 `ga_report_user_left` 与 `ga4_ad_group_{version|device_branding}_daily`。
  - `ga4_ad_group_new_user_taxed_ltv` 在当前 dev 库中仅 `_0` 列有非零值（`_1.._6` 为 0）；金标 SQL 严格按 `tianji-ads` 生产逻辑累加 `0..6`，后续切换至数据更全的 staging/镜像库时无需改动 SQL 即可直接检验 D1~D6 增量。
  - `mv_ads_material_performance` 的 `all_conversions_value` 自 `2026-11` 起有非零数据，因此涉及素材转化价值与转化 ROI 的评测切片均锁定在 `2026-11` 至 `2026-12-10`。

---

## 五、校验命令

```bash
# 离线校验全部 64 条样本的 Schema、只读 SQL 约束、dev/heldout 隔离与敏感信息扫描
uv run pytest tests/unit/test_eval_datasets.py -v
```
