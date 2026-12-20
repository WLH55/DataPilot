## Why

DataPilot currently has 30 live test warehouse tables (`tianji_bi`: 4 Doris + 26 MySQL) with four synthetic data inconsistencies (missing hourly dates & daily-vs-hourly mismatch, disjoint `slot_daily` month/project, missing natural months in `country_daily`, and mixed decimal/percentage `target_roi` units), zero active evaluation datasets in `evals/datasets/`, and no ready-to-import semantic YAML package to validate the full system end-to-end from browser governance setup through real multi-module analytics queries.

## What Changes

- **Test Warehouse Synthetic Data Fidelity Upgrade**: Upgrade `deploy/test-warehouse/seed_test_warehouse.py` (preserving 100% of intentional red-team and business traps: 3x `ad_network_type` fanout, IAA unobserved cohort retention triangle, cross-collation `ad_unit_last5` join, `projects.*_secret_file_name` placeholders, and soft-deleted asset tags) to fix four fidelity gaps:
  1. Expand Doris `ads_google_ads_realtime_daily` and `ads_google_ads_realtime_hourly` to cover **2 projects** across **7 continuous days** where daily sums match hourly sums identically;
  2. Populate MySQL `google_ads_ad_group_slot_daily` for the same active projects and date window as `google_ads_ad_group_country_daily` with reconciled total spend;
  3. Extend MySQL indicator-engine fact tables across **3 continuous full calendar months** so monthly summaries, MoM growth, and target ROI attainment evaluate cleanly;
  4. Standardize `config_project_target_roi.target_roi` to a consistent decimal ratio convention covering the full active date range.
- **Portable Frontend-Importable `tianji_bi` Semantic YAML Packs**: Author portable `SemanticBundle`-compatible YAML files under `evals/semantic_packs/tianji_bi/`—five focused per-topic YAML files (`01_realtime_doris.yaml`, `02_asset_doris_mysql.yaml`, `03_iaa_mysql.yaml`, `04_dashboard_mysql.yaml`, `05_report_home_monthly_mysql.yaml`) plus one combined bundle (`all_tianji_bi.yaml`)—designed to be uploaded directly through the `/admin` Semantic Catalog YAML import UI. Uses optional `domain` tags strictly for organization (no hardcoded cross-domain blocking) while encoding all 30 tables/columns, three-state additivity, partition specs, forbidden secret columns, multi-route `routes[]` metrics, anti-misjoin / anti-fanout / micro-unit `semantic_rules`, and certified `fewshots`.
- **5 Modular Evaluation Datasets (`dev_tuning` + `heldout_golden`)**: Create five topic-isolated evaluation suites strictly split into `evals/datasets/dev_tuning/` and `evals/datasets/heldout_golden/`—starting with standalone L1 Doris realtime daily/hourly (`01_realtime_doris`), followed by `02_asset_doris_mysql`, `03_iaa_mysql`, `04_dashboard_mysql`, and `05_report_home_monthly_mysql`—covering L1 SQL execution accuracy, L2 guardrail/anti-misjoin/missing-dimension refusal red-team cases, and L3 deep analysis & chart eligibility checks, with every reference SQL verified against live Docker Doris/MySQL via `verify_eval_snapshots.py`.
- **CLI Evaluation Runner & Full Browser E2E Verification**: Implement `scripts/run_evals.py` to execute selected topic suites (`--suite`, `--split dev_tuning|heldout_golden`, `--baseline`) against the DataPilot orchestrator, compute L1/L2/L3 pass rates and per-case `fixed / broke` flip ledgers, and complete a full end-to-end live verification from cold-start `/setup` → datasource & model UI setup → YAML import & embedding rebuild → department/role/RLS setup → real workbench Q&A + chart verification + eval run.

## Capabilities

### New Capabilities

- `tianji-test-warehouse-fidelity`: Deterministic upgraded seeding for the 30-table `tianji_bi` Doris + MySQL test warehouse reconciling realtime daily/hourly totals, slot-vs-country alignment, continuous 3-month indicator history, and consistent ROI targets while preserving all red-team business traps.
- `tianji-semantic-import-pack`: Ready-to-import `SemanticBundle` YAML files (5 modular packs + 1 combined pack) covering all 30 `tianji_bi` tables, columns, forbidden secret columns, governed `routes[]` metrics, anti-misjoin/anti-fanout rules, and certified few-shots for direct frontend UI import.
- `modular-eval-datasets-and-runner`: Five topic-scoped `dev_tuning` and `heldout_golden` evaluation datasets verified against live Docker Doris/MySQL snapshots, paired with an automated CLI evaluation runner outputting pass rates and `fixed / broke` regression flip ledgers.

### Modified Capabilities

*(None — purely additive evaluation datasets, semantic import packs, test warehouse seed fidelity upgrades, and eval CLI runner.)*

## Impact

- **Test Warehouse (`deploy/test-warehouse/`)**: Updated `seed_test_warehouse.py` and `verify_eval_snapshots.py` (supporting modular dataset filenames and cross-source assertions).
- **Semantic Packs (`evals/semantic_packs/tianji_bi/`)**: 6 validated YAML files (`01_realtime_doris.yaml` through `05_report_home_monthly_mysql.yaml` + `all_tianji_bi.yaml`) directly importable via `POST /api/v1/admin/semantic/import` and `SemanticStore.import_yaml()`.
- **Evaluation Datasets (`evals/`)**: Restored `evals/README.md`, 10 modular `.jsonl` files (5 under `evals/datasets/dev_tuning/`, 5 under `evals/datasets/heldout_golden/`), and `scripts/run_evals.py` (zero leakage between tuning and heldout splits).
- **Tests (`tests/unit/`, `tests/integration/`)**: Offline tests validating seed invariants, YAML pack schema compliance against `SemanticBundle`, dataset structural integrity & zero `dev_tuning`/`heldout_golden` overlap, and CLI runner flip-ledger computation; live E2E test & browser walkthrough after Change 1 (`platform-governance-console`) lands.
