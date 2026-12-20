## 1. Test Warehouse Synthetic Data Fidelity Upgrade

- [x] 1.1 Upgrade Doris realtime generation in `deploy/test-warehouse/seed_test_warehouse.py` to generate 2 projects across 7 continuous days × 24 hours (`ads_google_ads_realtime_hourly`) and derive exact micro-unit-reconciled `ads_google_ads_realtime_daily` country rows.
- [x] 1.2 Upgrade MySQL indicator-engine and dashboard generation in `deploy/test-warehouse/seed_test_warehouse.py` to cover 3 continuous full calendar months (`2026-09`..`2026-11`) for both active projects, reconcile `google_ads_ad_group_slot_daily` spend identically against `google_ads_ad_group_country_daily`, and unify `config_project_target_roi.target_roi` to decimal ratio units covering the full 3-month window while preserving all intentional traps (3x fanout, IAA unobserved retention triangle, cross-collation `ad_unit_last5`, soft-deleted tags, secret placeholders).
- [x] 1.3 Re-seed local Docker Doris & MySQL (`seed_test_warehouse.py --truncate`) and verify existing integration tests (`tests/integration/test_data_layer_live.py`) plus new fidelity assertions pass cleanly.

## 2. Portable Frontend-Importable `tianji_bi` Semantic YAML Packs

- [x] 2.1 Author `evals/semantic_packs/tianji_bi/01_realtime_doris.yaml` covering Doris realtime daily/hourly + `country_info`, micro-unit conversion metrics, hourly-no-country prohibition rule, alert-style period-over-period comparison guidance, and certified few-shots.
- [x] 2.2 Author `evals/semantic_packs/tianji_bi/02_asset_doris_mysql.yaml`, `03_iaa_mysql.yaml`, `04_dashboard_mysql.yaml`, and `05_report_home_monthly_mysql.yaml` covering all remaining 27 tables, three-state additivity, partition formats (`date` vs `int_yyyymmdd`), `projects.*_secret_file_name` `is_forbidden=true` flags, multi-route `routes[]` metrics, anti-misjoin/anti-fanout/incremental-LTV rules, and certified few-shots.
- [x] 2.3 Generate/validate the unified bundle `evals/semantic_packs/tianji_bi/all_tianji_bi.yaml` combining all 30 tables without duplicates and verify every pack passes `SemanticBundle` validation and idempotent import through `POST /api/v1/admin/semantic/import` (dry-run + commit).

## 3. Five Modular Evaluation Datasets (`dev_tuning` & `heldout_golden`)

- [x] 3.1 Author standalone suite 1 (`01_realtime_doris.jsonl`) in both `evals/datasets/dev_tuning/` and `evals/datasets/heldout_golden/` covering overview, daily/hourly trend, multi-dimensional drilldown, period-over-period alert comparisons, and hourly-by-country refusal red-team cases.
- [x] 3.2 Author suites 2–5 (`02_asset_doris_mysql.jsonl`, `03_iaa_mysql.jsonl`, `04_dashboard_mysql.jsonl`, `05_report_home_monthly_mysql.jsonl`) across `dev_tuning` and `heldout_golden` plus `evals/README.md`, ensuring zero case/question overlap between splits and zero overlap between semantic pack few-shots and `heldout_golden`.
- [x] 3.3 Update `deploy/test-warehouse/verify_eval_snapshots.py` to support the modular JSONL schema and cross-source DuckDB queries, then execute `--refresh-snapshots` against live Docker Doris & MySQL to verify 100% SQL execution success and populate deterministic `verified_snapshot` answers.

## 4. Automated CLI Evaluation Runner & Regression Flip Ledger

- [x] 4.1 Implement `scripts/run_evals.py` supporting `--suite`, `--split (dev_tuning|heldout_golden|all)`, `--mode`, `--limit`, `--delay-sec`, `--baseline`, and `--output`, invoking `AgentOrchestrator` with per-case RLS fixtures and grading L1 result equivalence, L2 guardrail/refusal behavior, and L3 grounded numbers + legal `ChartSpec`.
- [x] 4.2 Implement JSON + Markdown report output and baseline diffing (`fixed` / `broke` per-case flip ledger) inside `scripts/run_evals.py` (or a clean testable helper module under `evals/`).

## 5. Verification, Tests & Full Browser End-to-End Walkthrough

- [x] 5.1 Add offline unit tests validating all 6 `tianji_bi` YAML semantic packs against `SemanticBundle`, all 10 eval JSONL files for schema validity & zero `dev_tuning`/`heldout_golden`/few-shot leakage, and the eval grader + `fixed / broke` flip ledger logic.
- [x] 5.2 Pass all repository quality gates (`uv sync --locked`, `ruff check`, `ruff format --check`, `mypy`, `pytest -m "not eval and not integration" --cov`, `verify_eval_snapshots.py`) and independent read-only OCR review.
- [x] 5.3 Execute a complete live end-to-end acceptance walkthrough (after `platform-governance-console` is implemented): cold-start `/setup` → configure Doris & MySQL datasources in `/admin` → configure LLM & Jina Embed models in `/admin` → upload `all_tianji_bi.yaml` & rebuild embeddings → create department, invite colleague, assign roles & RLS → run live workbench Q&A + chart verification + `scripts/run_evals.py --suite 01_realtime_doris --split dev_tuning`.
