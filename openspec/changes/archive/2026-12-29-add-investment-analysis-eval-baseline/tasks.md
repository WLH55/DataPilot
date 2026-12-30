# Tasks

## 1. 14 表 MySQL 测试数仓与 1 年 ~189 万行流式造数

- [x] 1.1 编写 `deploy/test-warehouse/mysql_investment_14_schema.sql`（严格包含 D3 确定的 14 张表，不含 `google_ads_customer_account_mapping`），并在空库 `tianji_bi` 执行确认 `SHOW TABLES` 恰好返回 14 张表
- [x] 1.2 编写 `deploy/test-warehouse/seed_investment_14.py`（固定随机种子、流式分批写入、密码仅从 `--password-env` 或环境变量读取），覆盖 `2026-01-01 ~ 2026-12-28` 与全部 5 大业务暗坑（3 倍扇出、自然量 `0/0`、D0~D179 逐日非零递增与未成熟置 0、多段目标 ROI + 1 无配置项目、城市行 + 停用项目 + 12 占位敏感列 + 零花费/零新用户除零日）
- [x] 1.3 运行 `seed_investment_14.py --truncate` 完成灌库，并用只读 SQL 核验总行数在 180–200 万行区间（实测 1,885,473 行 / 2,755.83 MB）、`gad` 与 `d7` 各 > 50 万行且全部 7 张业务表均 > 10 万行，以及全部 5 大业务暗坑均可实库复现（如 `ltv_0 < ltv_6 < ltv_29 < ltv_89 < ltv_179`、裸连 vs Bridge 约 3 倍差异）

## 2. `investment_analysis` 语义资产包与在线发布

- [x] 2.1 编写 `evals/semantic_packs/investment_analysis.yaml`（1 模块、14 表、关键列与 12 机密列 `privacy: confidential` + `project_id` RLS、极简编码锚点、14 条 Join 边含 `"on":` 引号、67 个指标〔43 单表 + 24 复合〕、8 条规则含 `buyer_tag` 统一口径与动态天数展开规则、8 条黄金案例），确认文件内不含 `google_ads_customer_account_mapping` 或任何密钥
- [x] 2.2 通过在线 FastAPI (`http://127.0.0.1:8010/api/v1/semantic`) 注册并连通 `mysql_tianji_bi`，同步上述 14 张表；禁止用 CLI 注册数据源以避免内存 Fernet 密钥不一致
- [x] 2.3 通过在线 API 导入 `investment_analysis.yaml`（先 `preview=true` 后 `preview=false`），依次验证：`lint` 返回 `error_count = 0, warning_count = 0`、7 张业务表水位线刷新成功、14 条 Join 的 `probe-join` 全部 `matches_declared = true`、全部单表指标路由 `smoke-preview` 返回 `ok`（复合指标为 `skipped`）
- [x] 2.4 调用在线 API 发布 `investment_analysis` v1，确认 `embedding_sync.status = "synced"`（Gemini 向量同步成功）且 Web UI (`http://127.0.0.1:5173`) 可完整查看已发布模块资产

## 3. 严格隔离的 44 题双集评测基线与实库快照锁定

- [x] 3.1 构造并实库验证 `evals/datasets/dev_tuning/investment_analysis_v1.jsonl`（24 题：L1 16 题 + L2 5 题 + Retrieval 3 题，偏 Q1–Q3 与项目 1/2/3），逐题通过 `/playground/run-sql`、`/playground/check-sql` 与 `/playground/retrieve` 核验并锁定 `verified_snapshot` 与预期拦截码（含 >10 万行 `EXPLAIN` 成本拦截）
- [x] 3.2 构造并实库验证 `evals/datasets/heldout_golden/investment_analysis_v1.jsonl`（20 题：L1 12 题 + L2 5 题 + Retrieval 3 题，偏 Q3–Q4 与项目 4/5/6），确保覆盖无目标配置默认 `target_roi = 1`、未成熟边界、停用/城市过滤、`slot_daily` 缺失维度拒答，并与 `dev_tuning` 零 `case_id`/`question`/`gold_sql` 重叠

## 4. 离线自动化单测与全量门禁验证

- [x] 4.1 编写 `tests/unit/test_investment_analysis_pack.py`，离线验证：YAML 零 error/warning 体检与精确计数（14 表 / 14 Join / 67 指标 / 8 规则 / 8 案例）、44 题 Schema 与 `dev/heldout` 零泄漏、全部 28 条 L1 SQL 通过 Gate-2 `SqlGuardrail`（`dialect="mysql"` + RLS + 禁 `confidential`）、全部 AST 静态拦截类 L2 对抗 SQL 命中预期拦截码
- [x] 4.2 运行 `uv run python scripts/verify.py` 确认 6/6 全绿（`ruff check`、`ruff format --check`、`mypy`、`pytest`、`web typecheck`、`web build`），并核查 `git status` 与新增文件零硬编码密码/API Key

## Workflow follow-up

- 实施完成后如无问题，可按需运行 `/opsx-archive` 归档本变更并同步主 Spec。
