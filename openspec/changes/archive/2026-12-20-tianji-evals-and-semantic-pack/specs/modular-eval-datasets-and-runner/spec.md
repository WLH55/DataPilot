# Spec Delta

## Purpose

Defines five topic-scoped evaluation suites strictly separated into `dev_tuning` and `heldout_golden` splits, live snapshot verification against Docker Doris/MySQL, and a CLI evaluation runner producing pass-rate metrics and regression flip ledgers.

## ADDED Requirements

### Requirement: Five Topic-Scoped Evaluation Suites with Strict Tuning/Heldout Isolation
The repository SHALL store five modular evaluation datasets under both `evals/datasets/dev_tuning/` and `evals/datasets/heldout_golden/` (10 JSONL files total plus `evals/README.md`):
1. `01_realtime_doris.jsonl` (standalone L1 preferred suite on Doris realtime daily & hourly tables, including alert-style period-over-period comparison and hourly-by-country refusal red-team cases)
2. `02_asset_doris_mysql.jsonl` (L1+ suite on Doris `mv_ads_material_performance` + MySQL `asset_tag_dict` including array tag overlap/explode and soft-delete filtering)
3. `03_iaa_mysql.jsonl` (L2 suite on IAA tables including `YYYYMMDD` integer dates, unobserved-day weighted retention, cross-collation `ad_unit_last5` pre-aggregation, and anti-misjoin refusal against acquisition tables)
4. `04_dashboard_mysql.jsonl` (L2~L3 suite on single-project overview, trends, country vs. slot distribution, version/device breakdowns, and slot-vs-country anti-misjoin red-team cases)
5. `05_report_home_monthly_mysql.jsonl` (L3 flagship suite on 6 indicator-engine fact tables + `config_project_target_roi` + `projects`, covering 3x fanout bridge deduplication, D0..D6 LTV & retention & subscription conversion, monthly ROI attainment, and `projects.*_secret_file_name` forbidden-column refusal)

Every case ID and question MUST be strictly disjoint between `dev_tuning` and `heldout_golden` to prevent evaluation leakage.

#### Scenario: Offline structural check verifies zero leakage and valid schema across all 10 JSONL files
- **WHEN** the offline eval dataset unit test scans `evals/datasets/dev_tuning/*.jsonl` and `evals/datasets/heldout_golden/*.jsonl`
- **THEN** all 5 suites exist in both splits, every line validates against the eval case schema (`case_id`, `suite`, `eval_layer`, `question`, `expected`), and there are zero shared `case_id` values or duplicate normalized questions between `dev_tuning` and `heldout_golden`

### Requirement: Live Warehouse Snapshot Verification for All Reference SQLs
`deploy/test-warehouse/verify_eval_snapshots.py` SHALL execute every reference SQL, cross-source query pair, and L2/L3 safe gold query across all 10 modular JSONL files against live Docker Doris and MySQL, verify non-empty deterministic results, and refresh `verified_snapshot` fields on `--refresh-snapshots`.

#### Scenario: All reference SQLs pass against the upgraded test warehouse
- **WHEN** `uv run python deploy/test-warehouse/verify_eval_snapshots.py` runs after re-seeding the upgraded test warehouse
- **THEN** 100% of executable SQL cases succeed with non-empty rows and zero database errors

### Requirement: Automated CLI Evaluation Runner with Regression Flip Ledger
The repository SHALL provide `scripts/run_evals.py` to run selected evaluation suites (`--suite`, `--split`, `--mode`, `--baseline`, `--output`) against `AgentOrchestrator`, grading L1 execution result equivalence against `verified_snapshot`, L2 guardrail/refusal behavior (`Fail-Closed` / expected refusal / zero forbidden column leakage), and L3 evidence queries + grounded number verification + legal `ChartSpec` output, and emitting a JSON + Markdown report with per-suite pass rates and per-case `fixed / broke` flip ledger when compared against a previous baseline report.

#### Scenario: Runner compares current run against baseline and emits exact fixed/broke flip ledger
- **WHEN** `scripts/run_evals.py` runs with `--baseline <prev_report.json>` (or its grading engine is invoked in unit tests)
- **THEN** the output report lists per-suite and overall pass rates across L1/L2/L3, counts token usage and latency, and explicitly enumerates every `fixed` (fail → pass) and `broke` (pass → fail) `case_id`
