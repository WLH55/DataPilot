# DataPilot 评测集与语义资产导入包（`tianji_bi`）

本目录沉淀了面向企业级 30 表测试数仓（4 张 Apache Doris + 26 张 MySQL，`tianji_bi`）的 **5 大业务模块评测集** 与 **6 份开箱即用前端语义导入 YAML 包**。

---

## 1. 严格隔离原则（Anti-Leakage）

- **`evals/datasets/dev_tuning/`**：开发与调优集（30 题，每模块 6 题，`dt_*` 前缀），允许用于日常提示词、语义规则、检索与护栏迭代。
- **`evals/datasets/heldout_golden/`**：封存黄金集（30 题，每模块 6 题，`hg_*` 前缀），严禁将题目或 SQL 写入 `fewshots`、Prompt 或硬编码规则，仅用于发版前防退化验收。
- **零泄漏门禁**：`tests/unit/test_eval_datasets.py` 在每次 CI 离线自动校验：`dev_tuning` 与 `heldout_golden` 无重合 `case_id` / 问题文本，且 `evals/semantic_packs/tianji_bi/*.yaml` 中的所有 `fewshots` 与 `heldout_golden` 零重叠。

---

## 2. 五大业务模块评测集一览

| 套件文件名 | 业务模块 | 底层库 | 覆盖核心表与典型业务暗坑 | 题数（dev / heldout） |
| --- | --- | --- | --- | --- |
| `01_realtime_doris.jsonl` | 实时看板（首选 L1） | Doris | `ads_google_ads_realtime_daily` / `hourly` / `country_info`；微单位换算、日/小时严格对齐、日环比预警、小时表无国家拒答、RLS 隔离 | 6 / 6 |
| `02_asset_doris_mysql.jsonl` | 素材分析（L1+） | Doris + MySQL | `mv_ads_material_performance` + `asset_tag_dict`；`ARRAYS_OVERLAP` / `LATERAL VIEW EXPLODE`、软删除标签过滤、DuckDB 跨库联表、拦截 `mysql_catalog` | 6 / 6 |
| `03_iaa_mysql.jsonl` | IAA 变现分析（L2） | MySQL | `ga_report*` + `ga4_ad_event_daily` + `admob_report_unit`；`YYYYMMDD` 整数分区、1-based 倒三角加权留存、跨字符集预聚合联表、禁混联投放获客表 | 6 / 6 |
| `04_dashboard_mysql.jsonl` | 数据看板（L2~L3） | MySQL | `country_daily` / `slot_daily` / `version` / `device_branding` / `device_model`；`country_info` 过滤城市行、0-based `day_n`、国家表与广告位表禁直连、禁 `AVG(ctr)` | 6 / 6 |
| `05_report_home_monthly_mysql.jsonl` | 投放报表/BI首页/月度 ROI（L3 压轴） | MySQL | 6 张指标引擎事实表 + `config_project_target_roi` + `projects`；5 键预聚合消除 3x 扇出、增量 LTV `_0.._6` 累加、3 个连续自然月达标率与预估利润、`projects.*_secret_file_name` 禁查列封锁 | 6 / 6 |

---

## 3. 前端一键导入语义资产包（`evals/semantic_packs/tianji_bi/`）

全部 6 份 YAML 文件均严格符合 `SemanticBundle` 契约，可直接在管理后台「语义资产管理 -> 导入 YAML/JSON」上传（先干跑校验再确认导入，重复导入完全幂等）：

1. `01_realtime_doris.yaml`：单独体验 Doris 实时日/小时看板时可先只导入此包。
2. `02_asset_doris_mysql.yaml`：素材效果宽表 + MySQL 标签字典。
3. `03_iaa_mysql.yaml`：IAA 专项报告 + Firebase/AdMob 变现表。
4. `04_dashboard_mysql.yaml`：单项目数据看板 5 张事实表 + 枚举字典。
5. `05_report_home_monthly_mysql.yaml`：指标引擎 6 张事实表 + 8 张维表/目标 ROI 表（含 `projects` 5 个禁查密钥列标记）。
6. `all_tianji_bi.yaml`：全量 30 表合一总包（4 Doris + 26 MySQL，零重复）。

---

## 4. 常用命令

```bash
# 1. 重灌升级版确定性测试数仓（2 项目 x 10 天实时对齐 + 3 个连续完整自然月 + slot==country 对齐）
uv run python deploy/test-warehouse/seed_test_warehouse.py --truncate

# 2. 实库校验 10 份 JSONL 全部参考 SQL 并刷新 verified_snapshot
uv run python deploy/test-warehouse/verify_eval_snapshots.py --refresh-snapshots

# 3. 离线结构、语义包与防泄漏校验（CI 必跑）
uv run pytest tests/unit/test_eval_datasets.py

# 4. 运行自动化评测并产出 JSON/Markdown 报告与 fixed/broke 翻转账本
uv run python scripts/run_evals.py --suite 01_realtime_doris --split dev_tuning --limit 3 --delay-sec 1.5
uv run python scripts/run_evals.py --suite all --split heldout_golden --baseline evals/reports/prev.json --output evals/reports/latest.json
```
