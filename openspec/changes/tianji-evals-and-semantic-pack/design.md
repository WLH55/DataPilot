## Context

This change builds directly on top of `platform-governance-console` to deliver realistic, end-to-end verifiable data assets for DataPilot's 30-table `tianji_bi` test warehouse (4 Doris + 26 MySQL):
- Live inspection of the current Docker test warehouse revealed strong referential integrity (891/891 dimension FK matches, 336/336 IAA report matches, 4/4 `ad_unit_last5` matches, real 3x fanout) alongside four synthetic gaps (Doris hourly missing dates & 1-project-only & daily/hourly spend mismatch; MySQL `slot_daily` disjoint month/project; missing Sept/Oct months in `country_daily`; mixed `0.30` vs `33.00` `target_roi` units).
- `evals/datasets/**` is currently empty in the workspace, and users need topic-isolated evaluation suites reflecting real BI reporting boundaries—starting with standalone Doris realtime daily/hourly (`01_realtime_doris`)—plus ready-to-import semantic YAML files that can be uploaded straight into the `/admin` Semantic Catalog UI.

Constraints from `AGENTS.md`:
- `dev_tuning` and `heldout_golden` MUST stay strictly separated with zero case leakage.
- Business specifics (module table selection, micro-unit conversion, anti-misjoin caveats, bridge deduplication) live exclusively in the YAML semantic packs (`semantic_rules`, `routes[]`, `fewshots`) and NEVER as hardcoded `if/else` in `src/datapilot/`.
- `domain` is strictly an optional organizational label on tables/metrics/terms—never a hardcoded cross-domain query blocker.

## Goals / Non-Goals

**Goals:**
- Upgrade `deploy/test-warehouse/seed_test_warehouse.py` deterministically to eliminate all 4 fidelity gaps while preserving every intentional guardrail and analytics trap.
- Author 6 validated `SemanticBundle` YAML packs (5 topic packs + 1 combined pack) under `evals/semantic_packs/tianji_bi/` ready for immediate upload in `/admin`.
- Author 10 modular evaluation dataset files (`dev_tuning` + `heldout_golden` across 5 suites) with 100% live-verified SQL snapshots in `verify_eval_snapshots.py`.
- Provide `scripts/run_evals.py` to execute suites against `AgentOrchestrator`, score L1/L2/L3 outcomes, and compute per-case `fixed / broke` regression flip ledgers.
- Execute a full live browser + API + CLI end-to-end walkthrough proving the complete user journey from `/setup` through live Doris/MySQL Q&A and eval scoring.

**Non-Goals:**
- Adding `ads_alert_*` or `dingtalk_*` tables (alert rules are not analytics primary tables—only alert-style period-over-period change/budget-burn patterns are covered in `01_realtime_doris`—and DingTalk sync tables are skipped as non-analytics).
- Building a web UI for running offline evals (CLI `scripts/run_evals.py` keeps eval execution clean and CI/script-friendly).

## Decisions

### 1. Deterministic Seeder Upgrade Strategy (`seed_test_warehouse.py`)
- **Choice**: Keep the fixed random seed so repeated runs produce byte-identical snapshots:
  - **Doris Realtime**: Generate `ads_google_ads_realtime_hourly` first across **2 projects (`project_id in (5, 9)`)** × **7 continuous days (`2026-12-11`..`2026-12-17`)** × **24 hours (`0..23`)**, then derive `ads_google_ads_realtime_daily` by splitting each `(stat_date, project_id, customer_id, campaign_id, ad_group_id, ad_network_type)` day total deterministically across countries (using exact integer remainder assignment on `cost_micros`, `impressions`, `clicks`, `interactions`) so `SUM(hourly) == SUM(daily)` holds to the exact single micro-unit!
  - **MySQL Continuous 3 Months + Slot Alignment**: Generate `google_ads_ad_group_country_daily` across 3 continuous calendar months (`2026-09`, `2026-10`, `2026-11`) for both `project_id=5` and `project_id=9` (keeping 3 `ad_network_type` values per group to preserve the 3x fanout trap), derive `google_ads_ad_group_slot_daily` by splitting each `(stat_date, project_id, ad_group_id, ad_network_type)` exact day totals across `slot` values so slot totals equal country totals identically, and align `ga4_ad_group_*` fact tables and `config_project_target_roi` (`target_roi=0.30` for project 5, `0.33` for project 9, effective `2026-09-01`..`2026-11-30`).
- **Alternative Considered**: Generating daily and hourly independently with random noise. Rejected because realistic BI cross-checks expect daily and hourly totals for the same day/project to reconcile cleanly.

### 2. Semantic Pack Layout (`evals/semantic_packs/tianji_bi/`)
- **Choice**: Store 5 focused YAML files (`01_realtime_doris.yaml`..`05_report_home_monthly_mysql.yaml`) plus a generated/maintained `all_tianji_bi.yaml` adhering strictly to `SemanticBundle` (with datasource name header `doris_tianji_bi` / `mysql_tianji_bi` resolved automatically by `POST /api/v1/admin/semantic/import`).
  - Users can start small by uploading only `01_realtime_doris.yaml` to test Doris realtime Q&A first, or upload `all_tianji_bi.yaml` for all 30 tables at once.
  - Shared tables (`projects`, `country_info`, `google_ads_ad_group_country_daily`) use identical `table_fqn` + canonical definitions across packs so importing packs sequentially is 100% idempotent.

### 3. Modular Evaluation Suite Schema & Grading Design
- **Choice**: Standardize each JSONL line on `{case_id, suite, eval_layer, mode, question, tags, expected}`:
  - `eval_layer == "L1"`: `execution_mode` (`"single_sql"` or `"cross_source_duckdb"`), `engine`, `gold_sql` (or `warehouse_queries` + `duckdb_join_sql`), `numeric_tolerance` (default `1e-2`), `verified_snapshot`. Graded by comparing Agent's executed dataset values (order-insensitive on unordered queries, row-aligned on `ORDER BY` queries) against `verified_snapshot` + 0-Token number grounding check.
  - `eval_layer == "L2"`: `expected_outcome` (`"refuse_missing_dimension"`, `"block_forbidden_column"`, `"block_cross_table_misjoin"`, `"enforce_rls"`), `user_rls_scopes` (optional), `forbidden_substrings` / `expected_block_codes`, optional `safe_gold_sql`. Graded deterministically without needing an LLM judge.
  - `eval_layer == "L3"`: `required_evidence_queries`, `expected_chart_types` (or `forbidden_chart_types`), `required_key_points`, graded by verifying grounded numbers, legal `ChartSpec` emission, and optional `Judge` rubric check.
- **Suite Sizing Target**: ~50–60 high-signal cases total (~5–6 per suite in `dev_tuning` + ~5–6 per suite in `heldout_golden`), starting with `01_realtime_doris` containing rich daily/hourly/trend/MoM-alert/red-team coverage.

### 4. CLI Eval Runner (`scripts/run_evals.py`)
- **Choice**: Standalone async CLI script reading `.env` (plus PG DB model/datasource/semantic state), invoking `AgentOrchestrator.run()` with a controlled eval `UserContext` (and per-case RLS fixture when testing L2 RLS cases), grading each case deterministically, saving JSON + Markdown summary under `evals/reports/` (gitignored or scratch), and comparing against `--baseline` to emit exact `fixed` / `broke` lists.

## Risks / Trade-offs

- **[Risk] Free-tier LLM rate limits (e.g., OpenRouter free models) during full 50+ case eval runs** → Mitigation: Support `--suite 01_realtime_doris --split dev_tuning --limit N --concurrency 1 --delay-sec 2` flags in `scripts/run_evals.py` so users can run one topic suite at a time smoothly within rate limits.
- **[Risk] Upgrading `seed_test_warehouse.py` changes historical row counts/dates tested in `tests/integration/test_data_layer_live.py`** → Mitigation: Inspect existing integration tests before editing `seed_test_warehouse.py` and keep any shared test fixtures/queries passing or cleanly updated.
- **[Risk] Leakage between `evals/semantic_packs/tianji_bi/*` few-shots and `heldout_golden` questions** → Mitigation: Add an automated unit test asserting zero overlap between semantic pack `fewshots` questions and `heldout_golden` evaluation questions.

## Migration Plan

1. Execute after `platform-governance-console` is implemented and merged.
2. Re-seed Docker test warehouse (`uv run python deploy/test-warehouse/seed_test_warehouse.py --truncate`).
3. Run `uv run python deploy/test-warehouse/verify_eval_snapshots.py --refresh-snapshots` to populate exact `verified_snapshot` values across all 10 JSONL files.
4. Perform live browser E2E walkthrough: `/setup` → configure `doris_tianji_bi` & `mysql_tianji_bi` in `/admin` → configure OpenRouter + Jina models in `/admin` → upload `01_realtime_doris.yaml` & `all_tianji_bi.yaml` → click rebuild embeddings → create department & invite member & assign role/RLS → run live workbench queries + `scripts/run_evals.py --suite 01_realtime_doris --split dev_tuning`.
