# Spec Delta

## Purpose

Defines portable `SemanticBundle`-compatible YAML semantic packs for the 30-table `tianji_bi` warehouse (5 topic packs plus 1 combined bundle) ready for direct upload via the `/admin` Semantic Catalog import workflow.

## ADDED Requirements

### Requirement: Portable Per-Topic and Combined SemanticBundle YAML Packs for `tianji_bi`
The repository SHALL provide validated YAML files under `evals/semantic_packs/tianji_bi/` covering all 30 test warehouse tables (4 Doris + 26 MySQL):
- `01_realtime_doris.yaml` (Doris realtime daily & hourly + `country_info`)
- `02_asset_doris_mysql.yaml` (Doris `mv_ads_material_performance` + MySQL `asset_tag_dict`)
- `03_iaa_mysql.yaml` (MySQL 6 IAA fact tables + `ga_report` header table)
- `04_dashboard_mysql.yaml` (MySQL country, slot, version, device branding, and device model tables)
- `05_report_home_monthly_mysql.yaml` (MySQL 6 indicator-engine fact tables + 7 dimension/target-ROI tables)
- `all_tianji_bi.yaml` (complete unified pack)

Each file SHALL pass `SemanticBundle` validation and import cleanly via `POST /api/v1/admin/semantic/import` (and `SemanticStore.import_yaml`) with zero manual edits.

#### Scenario: Every semantic YAML pack passes dry-run validation and idempotent import
- **WHEN** each YAML file under `evals/semantic_packs/tianji_bi/` is validated against `SemanticBundle` and imported twice into PostgreSQL
- **THEN** dry-run validation succeeds with zero errors, all tables/columns/metrics/terms/rules/fewshots import cleanly, and the second import is strictly idempotent with zero duplicate records

### Requirement: Complete Business Rules, Multi-Route Metrics, Forbidden Columns, and Soft Topic Tags
The `tianji_bi` semantic packs SHALL encode optional `domain` tags strictly as organizational labels (never hardcoding cross-domain blocking in engine code), mark all `projects.*_secret_file_name` and `ads_yaml_file_name` columns as `is_forbidden=true`, declare three-state additivity (`additive`, `semi_additive`, `non_additive`) and partition specs (`date` vs `int_yyyymmdd`), configure multi-table `routes[]` on shared metrics (e.g., spend, CTR, ROAS), and include explicit `semantic_rules` covering micro-unit conversion (`cost_micros / 1000000.0`), hourly-no-country prohibition, anti-cross-fact-table misjoin (`slot_daily` vs `country_daily`, IAA `ga_report_*` vs acquisition `ga4_ad_group_new_user*`), 3x `ad_network_type` bridge deduplication, and incremental daily LTV summing (`total_revenue_0..N`).

#### Scenario: Semantic packs explicitly protect secret columns and document business traps
- **WHEN** inspecting `all_tianji_bi.yaml` and topic packs
- **THEN** every `*_secret_file_name` and `ads_yaml_file_name` column on `projects` carries `is_forbidden: true`, every ratio metric (`ctr`, `cpc`, `cpa`, `roas`, `retention_rate`, `roi`) carries `additivity: "non_additive"`, and explicit `semantic_rules` document each known join/granularity pitfall
