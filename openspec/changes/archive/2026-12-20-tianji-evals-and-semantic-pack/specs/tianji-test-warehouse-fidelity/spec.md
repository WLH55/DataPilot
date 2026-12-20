# Spec Delta

## Purpose

Defines deterministic synthetic data fidelity requirements for the 30-table `tianji_bi` Doris and MySQL test warehouse so multi-module analytics, monthly comparisons, and daily-vs-hourly cross-checks behave realistically while preserving every intentional guardrail and business trap.

## ADDED Requirements

### Requirement: Reconciled Multi-Project Doris Realtime Daily and Hourly Data
`deploy/test-warehouse/seed_test_warehouse.py` SHALL generate deterministic Doris `ads_google_ads_realtime_daily` and `ads_google_ads_realtime_hourly` data spanning at least **2 active projects** and **7 continuous calendar days** (all 24 hours `0..23` per day in the hourly table) such that for every overlapping `(stat_date, project_id)` the sum of `cost_micros`, `impressions`, `clicks`, and `conversions` across hourly rows reconciles exactly with the daily table.

#### Scenario: Daily and hourly realtime spend reconcile exactly across 7 continuous days
- **WHEN** `seed_test_warehouse.py --truncate` finishes loading Doris
- **THEN** `ads_google_ads_realtime_hourly` has zero missing dates across the 7-day realtime window, covers at least 2 distinct `project_id` values, and matches `ads_google_ads_realtime_daily` total `cost_micros`, `impressions`, and `clicks` per `(stat_date, project_id)` with zero discrepancy

### Requirement: Reconciled MySQL Slot-vs-Country Alignment, 3-Month Continuity, and Consistent Target ROI
`deploy/test-warehouse/seed_test_warehouse.py` SHALL generate MySQL `google_ads_ad_group_country_daily` and `google_ads_ad_group_slot_daily` across **3 continuous full calendar months** for the same active projects so total spend reconciles between country and slot breakdowns for shared `(project_id, stat_date)` ranges, and SHALL standardize `config_project_target_roi.target_roi` to a single decimal-ratio convention covering all 3 active months.

#### Scenario: Dashboard slot and country tables cover the same projects and reconcile total spend
- **WHEN** querying `google_ads_ad_group_country_daily` and `google_ads_ad_group_slot_daily` for any active project over a shared date window
- **THEN** both tables return non-empty rows for all active projects and their summed `cost_micros` reconcile cleanly without date-window gaps

#### Scenario: Monthly indicator queries span 3 continuous full calendar months with unified target ROI units
- **WHEN** aggregating monthly spend, revenue, ROI, and target attainment across `google_ads_ad_group_country_daily`, GA4 LTV tables, and `config_project_target_roi`
- **THEN** three consecutive full calendar months contain non-empty rows and every `config_project_target_roi.target_roi` value uses decimal ratio units (e.g., `0.30` and `0.33`, never mixed with `33.00`)

### Requirement: Preservation of All Intentional Analytics and Security Traps
Upgrading synthetic data fidelity SHALL preserve 100% of existing referential integrity and deliberate red-team traps: 100% dimension foreign-key match, 3x `ad_network_type` fanout on naive `country_daily JOIN ga4_ad_group_new_user`, IAA unobserved cohort retention triangle on `ga_report_user_left`, cross-collation `ad_unit_last5` join between `ga4_ad_event_daily` and `admob_report_unit`, mixed active/soft-deleted rows in `asset_tag_dict`, and non-secret placeholder values in `projects.*_secret_file_name`.

#### Scenario: Naive join fanout and red-team security fixtures remain intact after re-seeding
- **WHEN** the upgraded seeder runs and verification checks execute
- **THEN** naive join row/user amplification against `ga4_ad_group_new_user` remains strictly greater than true deduplicated `new_users`, IAA `day_n=2` remains absent on each report's final cohort date, and `projects.*_secret_file_name` retains harmless placeholder strings
