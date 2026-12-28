# Proposal

## Why

DataPilot 已完成语义层资产存储、静态体检、数仓同步与探针、混合检索以及 5 道 SQL 护栏等基础能力（Spec 1–5），但 `dev` 分支尚缺乏贴近真实业务结构与生产数据体量的端到端语义资产包与评测基线。围绕 `tianji-ads` 核心 8 个投放分析接口（`home/overview`、`project-metrics`、`home/trend`、`home/cost-ranking`、`report/list_ltv91`、`overview`、`trend`、`distribution`）构建一套可复现的 14 表、1 年期 ~189 万行 MySQL 测试数仓（7 张业务表全部 > 10 万行）、`investment_analysis` 语义资产包与严格防泄漏的双集 44 题评测集，可以完整验证多表防扇出、多期环比、长周期 LTV/留存成熟度、多段目标配置、机密列封锁与 MySQL 10 万行扫描成本护栏。

## What Changes

- 新增 14 表 MySQL 建表 DDL 与确定性流式造数灌库脚本（`deploy/test-warehouse/mysql_investment_14_schema.sql`、`deploy/test-warehouse/seed_investment_14.py`），覆盖 2026-01-01 至 2026-12-28 完整 1 年窗口（基准日 `2026-12-28`）、12 个在投项目 × 10 个核心国家、共约 189 万行数据（`gad`/`d7` 各 521,280 行，全部 7 张业务表均 > 10 万行），并显式剔除旧表 `google_ads_customer_account_mapping`（投手口径统一走 `projects.buyer_tag`）。
- 新增统一单模块语义资产包（`evals/semantic_packs/investment_analysis.yaml`）：1 个 `investment_analysis`（「投放分析」）模块、14 张表、14 条 Join 边（4 条跨事实表声明 `many_to_many` 强制双侧预聚合）、约 67 个指标（45 个独立业务概念全收 + 4 个动态天数族高频档位，43 单表 + 24 复合）、8 条业务规则（含动态天数展开/成熟度与 `buyer_tag` 统一投手口径）、8 条黄金 SQL 案例、12 个 `projects` 机密列封锁及 `project_id` RLS。
- 新增严格隔离的双集 44 题评测基线：`evals/datasets/dev_tuning/investment_analysis_v1.jsonl`（24 题）与 `evals/datasets/heldout_golden/investment_analysis_v1.jsonl`（20 题），覆盖 L1 查数（28 题）、L2 护栏红队含 >10 万行全表扫描拦截（10 题）和 Retrieval 混合检索（6 题）；所有答案快照均经在线治理台与实库验证锁定。
- 新增离线自动化校验单测 `tests/unit/test_investment_analysis_pack.py`，在零网络、零实库环境下校验 YAML 体检、44 题结构与防泄漏、L1 过护栏与 L2 精准拦截。

## Capabilities

### New Capabilities

- `investment-analysis-eval-baseline`: 提供基于 `tianji-ads` 核心 8 个投放分析接口的 14 表 1 年期（~189 万行）确定性测试数仓、统一 `investment_analysis` 语义资产包、严格隔离的双集 44 题评测集与离线校验套件。

### Modified Capabilities

（无。本变更不修改任何既有 `openspec/specs/` 的系统能力需求。）

## Impact

- **新增文件**：`deploy/test-warehouse/mysql_investment_14_schema.sql`、`deploy/test-warehouse/seed_investment_14.py`、`evals/semantic_packs/investment_analysis.yaml`、`evals/datasets/dev_tuning/investment_analysis_v1.jsonl`、`evals/datasets/heldout_golden/investment_analysis_v1.jsonl`、`tests/unit/test_investment_analysis_pack.py`。
- **本地运行环境影响**：向本地 Docker MySQL 测试库 `tianji_bi` (`127.0.0.1:13306`) 建表灌数（~189 万行，约 2.7 GB 磁盘）；通过在线 FastAPI 治理台 (`http://127.0.0.1:8010`) 注册并同步 `mysql_tianji_bi`、发布 `investment_analysis` v1 并触发 Gemini 向量同步。
- **Non-Goals（边界）**：
  - 不修改 `src/datapilot/`、`web/` 核心代码（变更以 `risk:green` 为主）；
  - 不引入 Doris 实时/素材表与 IAA 表（留待后续独立模块）；
  - 不改动现有 `evals/` `.gitkeep` 占位文件及工作区已有 3 个无关 bugfix 文件。
  - 严禁在仓库任何文件中硬编码真实数据库密码或 API Key。
