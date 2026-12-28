"""Deterministic streaming seeder for the 14-table investment_analysis MySQL warehouse.

Covers a full 1-year window (2026-01-01 ~ 2026-12-28, reference_date = 2026-12-28)
and ~1,885,473 rows (12 active projects x 10 core countries, all 7 business tables > 100k rows)
while reproducing all 5 required business pitfalls:
1. 3x fan-out on google_ads_ad_group_country_daily (3 ad_network_type rows per 5-key).
2. Mixed paid + natural (campaign_id=0, ad_group_id=0) traffic in GA4 new_user / taxed_ltv.
3. Full D0~D179 non-zero daily LTV increments, D1~D13 retention, D0~D29 subscription events,
   with immature days (cohort_date + d >= reference_date) forced to 0.
4. Multi-period config_project_target_roi for 11 active projects (non-overlapping) and zero config
   for active project 6 (testing default target_roi=1 and target_daily_cost=NULL).
5. Dirty country_info city rows, 1 disabled project (status=1), 12 synthetic placeholder
   confidential columns, and division-by-zero boundary dates on project 5.
"""

from __future__ import annotations

import argparse
import os
import random
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pymysql

START_DATE = date(2026, 1, 1)
REFERENCE_DATE = date(2026, 12, 28)
UPDATED_AT = datetime(2026, 12, 28, 8, 0, 0)

ALL_TABLES: tuple[str, ...] = (
    "google_ads_ad_group_country_daily",
    "google_ads_ad_group_slot_daily",
    "google_ads_ad_group_country_d7",
    "ga4_ad_group_new_user",
    "ga4_ad_group_new_user_taxed_ltv",
    "ga4_ad_group_new_user_left",
    "ga4_ad_group_new_user_subscription_ltv",
    "projects",
    "config_project_target_roi",
    "google_ads_customer_account",
    "google_ads_campaign",
    "google_ads_ad_group",
    "country_info",
    "config_ad_dimension_enum",
)


@dataclass(frozen=True, slots=True)
class ProjectSpec:
    project_id: int
    property_name: str
    project_type: int  # 1=android, 2=ios
    category: str
    buyer_tag: str
    property_id: str
    customer_id: int
    status: int  # 0=active, 1=disabled
    cost_scale: float
    arppu_scale: float


ACTIVE_PROJECTS: tuple[ProjectSpec, ...] = (
    ProjectSpec(
        1, "AppAlpha_Android", 1, "Tools", "buyer_alice", "100001", 1001001001, 0, 1.0, 1.0
    ),
    ProjectSpec(2, "AppBeta_iOS", 2, "Tools", "buyer_alice", "100002", 1002002002, 0, 1.25, 1.35),
    ProjectSpec(3, "GameGamma_Android", 1, "Games", "buyer_bob", "100003", 1003003003, 0, 1.5, 1.2),
    ProjectSpec(4, "GameDelta_iOS", 2, "Games", "buyer_bob", "100004", 1004004004, 0, 1.15, 1.45),
    ProjectSpec(
        5, "AppEpsilon_Android", 1, "Tools", "buyer_carol", "100005", 1005005005, 0, 0.9, 1.05
    ),
    ProjectSpec(6, "GameZeta_iOS", 2, "Games", "buyer_carol", "100006", 1006006006, 0, 0.8, 1.15),
    ProjectSpec(7, "AppEta_Android", 1, "Tools", "buyer_dave", "100007", 1007007007, 0, 1.1, 1.1),
    ProjectSpec(8, "GameTheta_iOS", 2, "Games", "buyer_dave", "100008", 1008008008, 0, 1.35, 1.4),
    ProjectSpec(9, "AppIota_Android", 1, "Tools", "buyer_eva", "100009", 1009009009, 0, 0.95, 1.0),
    ProjectSpec(10, "GameKappa_iOS", 2, "Games", "buyer_eva", "100010", 1010010010, 0, 1.4, 1.3),
    ProjectSpec(
        11, "AppLambda_Android", 1, "Tools", "buyer_alice", "100011", 1011011011, 0, 0.85, 1.12
    ),
    ProjectSpec(12, "GameMu_iOS", 2, "Games", "buyer_bob", "100012", 1012012012, 0, 1.2, 1.28),
)
DISABLED_PROJECT = ProjectSpec(
    99, "LegacyDisabledApp", 1, "Tools", "buyer_legacy", "100099", 1009909909, 1, 0.0, 0.0
)

CORE_COUNTRIES: tuple[tuple[str, int, float], ...] = (
    ("US", 2840, 1.45),
    ("ID", 2360, 0.72),
    ("IN", 2356, 0.65),
    ("BR", 2076, 0.88),
    ("MX", 2484, 0.84),
    ("TR", 2792, 0.78),
    ("JP", 2392, 1.38),
    ("KR", 2410, 1.30),
    ("GB", 2826, 1.40),
    ("DE", 2276, 1.28),
)
NATURAL_COUNTRIES: tuple[str, ...] = ("US", "ID", "IN", "BR", "JP")

NETWORKS: tuple[tuple[str, float], ...] = (
    ("2", 0.45),  # SEARCH
    ("4", 0.30),  # CONTENT
    ("8", 0.25),  # YOUTUBE
)
NETWORK_SLOTS: tuple[tuple[str, str, float], ...] = (
    ("2", "2", 0.28),
    ("2", "3", 0.17),
    ("4", "4", 0.18),
    ("4", "7", 0.12),
    ("8", "4", 0.15),
    ("8", "7", 0.10),
)

ZERO_COST_DATE = date(2026, 6, 15)
ZERO_NEW_USER_DATE = date(2026, 6, 16)
ZERO_BOUNDARY_PROJECT_ID = 5

QUARTERS: tuple[tuple[date, date], ...] = (
    (date(2026, 1, 1), date(2026, 3, 31)),
    (date(2026, 4, 1), date(2026, 6, 30)),
    (date(2026, 7, 1), date(2026, 9, 30)),
    (date(2026, 10, 1), date(2026, 12, 28)),
)

# Precomputed decay weights so D0 < D6 < D29 < D89 < D179 and day increments are positive.
LTV_DAY_WEIGHTS: tuple[float, ...] = tuple(
    (0.32 if d == 0 else 0.14 / (d**0.85)) for d in range(180)
)
RETENTION_RATES: tuple[float, ...] = tuple(
    (0.46 / ((d + 0.6) ** 0.55) if 1 <= d <= 13 else 0.0) for d in range(1, 181)
)
SUB_DAY_WEIGHTS: tuple[float, ...] = tuple(
    (0.35 if d == 0 else 0.12 / (d**0.9) if d <= 29 else 0.0) for d in range(31)
)


def _iter_dates(start: date, end: date) -> Iterable[date]:
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)


def _insert_batches(
    conn: pymysql.connections.Connection[Any],
    sql: str,
    rows_iter: Iterable[tuple[Any, ...]],
    batch_size: int,
) -> int:
    total = 0
    batch: list[tuple[Any, ...]] = []
    with conn.cursor() as cur:
        for row in rows_iter:
            batch.append(row)
            if len(batch) >= batch_size:
                cur.executemany(sql, batch)
                total += len(batch)
                batch.clear()
        if batch:
            cur.executemany(sql, batch)
            total += len(batch)
            batch.clear()
    conn.commit()
    return total


def _build_ad_units() -> tuple[
    list[tuple[int, int, int, int, int, int, str, str]],
    list[
        tuple[
            int, int, int, int, str, str, str, int, str, datetime | None, datetime | None, datetime
        ]
    ],
    list[tuple[int, int, int, int, str, str, int, int, datetime]],
]:
    accounts: list[tuple[int, int, int, int, int, int, str, str]] = []
    campaigns: list[
        tuple[
            int, int, int, int, str, str, str, int, str, datetime | None, datetime | None, datetime
        ]
    ] = []
    ad_groups: list[tuple[int, int, int, int, str, str, int, int, datetime]] = []
    for p in ACTIVE_PROJECTS:
        accounts.append((p.project_id, 9000000001, p.customer_id, 0, 0, 0, "USD", "Asia/Shanghai"))
        for c_idx in (1, 2):
            cid = p.project_id * 1000 + c_idx
            campaigns.append(
                (
                    p.project_id,
                    cid,
                    p.customer_id,
                    cid,
                    f"{p.property_name}_Camp_{c_idx}",
                    "MULTI_CHANNEL" if c_idx == 1 else "VIDEO",
                    "TARGET_ROAS",
                    2,
                    "SERVING",
                    datetime(2026, 1, 1, 0, 0, 0),
                    None,
                    UPDATED_AT,
                )
            )
            for g_idx in (1, 2):
                gid = cid * 100 + g_idx
                ad_groups.append(
                    (
                        p.project_id,
                        gid,
                        cid,
                        p.customer_id,
                        f"{p.property_name}_C{c_idx}_AG{g_idx}",
                        "APP_AD_GROUP",
                        850000 + (g_idx * 100000),
                        2,
                        UPDATED_AT,
                    )
                )
    return accounts, campaigns, ad_groups


def _seed_dimensions(
    conn: pymysql.connections.Connection[Any],
) -> list[tuple[ProjectSpec, int, int]]:
    placeholder_json = '{"placeholder": true, "env": "synthetic_test"}'
    proj_rows: list[tuple[Any, ...]] = []
    for p in (*ACTIVE_PROJECTS, DISABLED_PROJECT):
        plat = "android" if p.project_type == 1 else "ios"
        proj_rows.append(
            (
                p.project_id,
                p.property_name,
                p.project_type,
                f"dev_account_{p.project_id}",
                datetime(2025, 6, 1, 0, 0, 0),
                p.category,
                f"com.datapilot.demo.{p.property_name.lower()}",
                f"sku_{p.project_id}",
                f"unity_{p.project_id}",
                "IAA_IAP",
                "prod",
                p.property_id,
                plat,
                f"placeholder_ga_secret_{p.project_id}.json",
                f"pub-{p.project_id:012d}",
                f"ca-app-pub-{p.project_id:012d}~100",
                f"placeholder_admob_secret_{p.project_id}.json",
                str(p.customer_id),
                f"placeholder_ads_secret_{p.project_id}.json",
                f"placeholder_ads_config_{p.project_id}.yaml",
                f"dp-synthetic-{p.project_id}",
                f"analytics_{p.property_id}",
                f"placeholder_bq_secret_{p.project_id}.json",
                placeholder_json,
                placeholder_json,
                placeholder_json,
                placeholder_json,
                placeholder_json,
                placeholder_json,
                placeholder_json,
                p.status,
                7,
                p.category,
                p.buyer_tag,
                UPDATED_AT,
                UPDATED_AT,
            )
        )
    proj_sql = (
        "INSERT INTO projects ("
        "id, property_name, project_type, account, online_time, category, package_id, "
        "sku_parent_identifier, unity_project_id, business, server, property_id, platform, "
        "ga_secret_file_name, publisher_id, admob_appid, admob_secret_file_name, customer_id, "
        "ads_secret_file_name, ads_yaml_file_name, cloud_project_id, bigquery_db, "
        "bq_secret_file_name, ga, admob, ads, bigquery, appstore, facebook, gp_financial, "
        "status, days, high_category, buyer_tag, add_time, update_time"
        ") VALUES (" + ", ".join(["%s"] * 36) + ")"
    )
    _insert_batches(conn, proj_sql, proj_rows, 50)

    # Pitfall 4: Non-overlapping multi-period target ROI for 11 projects; ZERO rows for project 6.
    roi_rows: list[tuple[Any, ...]] = []
    for p in ACTIVE_PROJECTS:
        if p.project_id == 6:
            continue
        for q_idx, (q_start, q_end) in enumerate(QUARTERS):
            target_roi = round(0.55 + (p.project_id * 0.03) + (q_idx * 0.02), 6)
            goal_roi = round(target_roi + 0.15, 6)
            # Leave project 5 Q4 target_daily_cost NULL to test missing target handling.
            if p.project_id == 5 and q_idx == 3:
                target_daily_cost: float | None = None
            else:
                target_daily_cost = round(1200.0 * p.cost_scale * (1.0 + q_idx * 0.08), 6)
            roi_rows.append(
                (
                    p.project_id,
                    p.property_name,
                    100 + p.project_id,
                    target_roi,
                    target_daily_cost,
                    goal_roi,
                    q_start,
                    q_end,
                    UPDATED_AT,
                    UPDATED_AT,
                )
            )
    roi_sql = (
        "INSERT INTO config_project_target_roi ("
        "project_id, project_name, uid, target_roi, target_daily_cost, goal_roi, "
        "effective_start_date, effective_end_date, create_time, update_time"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(conn, roi_sql, roi_rows, 50)

    # Pitfall 5: 13 countries (parent_geo_target='') + 2 city rows (parent_geo_target!='').
    country_rows: list[tuple[Any, ...]] = [
        (
            2840,
            "US",
            "United States",
            "Country",
            "United States",
            "",
            "Active",
            UPDATED_AT,
            UPDATED_AT,
        ),
        (2360, "ID", "Indonesia", "Country", "Indonesia", "", "Active", UPDATED_AT, UPDATED_AT),
        (2356, "IN", "India", "Country", "India", "", "Active", UPDATED_AT, UPDATED_AT),
        (2076, "BR", "Brazil", "Country", "Brazil", "", "Active", UPDATED_AT, UPDATED_AT),
        (2484, "MX", "Mexico", "Country", "Mexico", "", "Active", UPDATED_AT, UPDATED_AT),
        (2792, "TR", "Turkey", "Country", "Turkey", "", "Active", UPDATED_AT, UPDATED_AT),
        (2392, "JP", "Japan", "Country", "Japan", "", "Active", UPDATED_AT, UPDATED_AT),
        (2410, "KR", "South Korea", "Country", "South Korea", "", "Active", UPDATED_AT, UPDATED_AT),
        (
            2826,
            "GB",
            "United Kingdom",
            "Country",
            "United Kingdom",
            "",
            "Active",
            UPDATED_AT,
            UPDATED_AT,
        ),
        (2276, "DE", "Germany", "Country", "Germany", "", "Active", UPDATED_AT, UPDATED_AT),
        (2250, "FR", "France", "Country", "France", "", "Active", UPDATED_AT, UPDATED_AT),
        (2704, "VN", "Vietnam", "Country", "Vietnam", "", "Active", UPDATED_AT, UPDATED_AT),
        (2764, "TH", "Thailand", "Country", "Thailand", "", "Active", UPDATED_AT, UPDATED_AT),
        (
            1023191,
            "US",
            "New York",
            "City",
            "New York,New York,United States",
            "2840",
            "Active",
            UPDATED_AT,
            UPDATED_AT,
        ),
        (
            1007700,
            "ID",
            "Jakarta",
            "City",
            "Jakarta,Indonesia",
            "2360",
            "Active",
            UPDATED_AT,
            UPDATED_AT,
        ),
    ]
    country_sql = (
        "INSERT INTO country_info ("
        "country_id, country_code, country_name, target_type, canonical_name, "
        "parent_geo_target, status, add_time, update_time"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(conn, country_sql, country_rows, 50)

    enum_rows: list[tuple[Any, ...]] = [
        ("google", "ad_network_type", 0, "UNSPECIFIED", "Unspecified", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 1, "UNKNOWN", "Unknown", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 2, "SEARCH", "Google Search", UPDATED_AT, UPDATED_AT),
        (
            "google",
            "ad_network_type",
            3,
            "SEARCH_PARTNERS",
            "Search Partners",
            UPDATED_AT,
            UPDATED_AT,
        ),
        ("google", "ad_network_type", 4, "CONTENT", "Display Network", UPDATED_AT, UPDATED_AT),
        (
            "google",
            "ad_network_type",
            5,
            "YOUTUBE_SEARCH",
            "YouTube Search",
            UPDATED_AT,
            UPDATED_AT,
        ),
        ("google", "ad_network_type", 6, "YOUTUBE_WATCH", "YouTube Watch", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 7, "MIXED", "Mixed Network", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 8, "YOUTUBE", "YouTube", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 9, "GOOGLE_TV", "Google TV", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 10, "DISCOVER", "Discover", UPDATED_AT, UPDATED_AT),
        ("google", "ad_network_type", 11, "GMAIL", "Gmail", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 0, "UNSPECIFIED", "Unspecified", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 1, "UNKNOWN", "Unknown", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 2, "SEARCH_TOP", "Search Top", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 3, "SEARCH_OTHER", "Search Other", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 4, "CONTENT", "Display Content", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 5, "SEARCH_PARTNER_TOP", "Search Partner Top", UPDATED_AT, UPDATED_AT),
        (
            "google",
            "slot",
            6,
            "SEARCH_PARTNER_OTHER",
            "Search Partner Other",
            UPDATED_AT,
            UPDATED_AT,
        ),
        ("google", "slot", 7, "MIXED", "Mixed Placement", UPDATED_AT, UPDATED_AT),
        ("google", "slot", 8, "UNKNOWN_SLOT", "Unknown Slot", UPDATED_AT, UPDATED_AT),
    ]
    enum_sql = (
        "INSERT INTO config_ad_dimension_enum ("
        "platform, enum_type, enum_num, enum_code, enum_name, created_at, updated_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(conn, enum_sql, enum_rows, 50)

    accounts_meta, camp_rows, ag_rows = _build_ad_units()
    acc_rows = [
        (
            pid,
            mgr,
            cid,
            f"customers/{cid}",
            f"DP_Account_{pid}",
            curr,
            tz,
            2,
            0,
            UPDATED_AT,
        )
        for (pid, mgr, cid, _a, _b, _c, curr, tz) in accounts_meta
    ]
    acc_sql = (
        "INSERT INTO google_ads_customer_account ("
        "project_id, manager_customer_id, customer_id, customer_name, descriptive_name, "
        "currency_code, time_zone, status, is_test_account, updated_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(conn, acc_sql, acc_rows, 50)

    camp_sql = (
        "INSERT INTO google_ads_campaign ("
        "project_id, campaign_id, customer_id, campaign_name, channel_type, "
        "bidding_strategy_type, status, serving_status, start_date, end_date, updated_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(
        conn,
        camp_sql,
        [(r[0], r[1], r[2], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[11]) for r in camp_rows],
        50,
    )

    ag_sql = (
        "INSERT INTO google_ads_ad_group ("
        "project_id, ad_group_id, campaign_id, customer_id, ad_group_name, "
        "ad_group_type, cpc_bid_micros, status, updated_at"
        ") VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
    )
    _insert_batches(conn, ag_sql, ag_rows, 50)

    proj_by_id = {p.project_id: p for p in ACTIVE_PROJECTS}
    return [(proj_by_id[r[0]], r[2], r[1]) for r in ag_rows]


def _seed_gad_and_d7(
    conn: pymysql.connections.Connection[Any],
    ad_units: Sequence[tuple[ProjectSpec, int, int]],
    seed: int,
) -> dict[str, int]:
    rng = random.Random(seed + 101)
    gad_sql = (
        "INSERT INTO google_ads_ad_group_country_daily ("
        "project_id, stat_date, customer_id, campaign_id, ad_group_id, country_criterion_id, "
        "ad_network_type, country_code, impressions, clicks, cost_micros, conversions, "
        "conversions_value, all_conversions_value, ctr, cpc_micros, cpm_micros, "
        "video_views, view_through_conversions, updated_at"
        ") VALUES (" + ", ".join(["%s"] * 20) + ")"
    )
    d7_cols = [
        "project_id",
        "stat_date",
        "customer_id",
        "campaign_id",
        "ad_group_id",
        "country_criterion_id",
        "ad_network_type",
        "country_code",
    ]
    for d in range(8):
        d7_cols.append(f"conversions_value_{d}")
        d7_cols.append(f"all_conversions_value_{d}")
    d7_cols.append("updated_at")
    d7_sql = (
        f"INSERT INTO google_ads_ad_group_country_d7 ({', '.join(d7_cols)}) "
        f"VALUES ({', '.join(['%s'] * len(d7_cols))})"
    )

    slot_sql = (
        "INSERT INTO google_ads_ad_group_slot_daily ("
        "project_id, stat_date, customer_id, campaign_id, ad_group_id, ad_network_type, "
        "slot, impressions, clicks, cost_micros, conversions, conversions_value, "
        "ctr, cpc_micros, cpm_micros, view_through_conversions, updated_at"
        ") VALUES (" + ", ".join(["%s"] * 17) + ")"
    )

    gad_batch: list[tuple[Any, ...]] = []
    d7_batch: list[tuple[Any, ...]] = []
    slot_batch: list[tuple[Any, ...]] = []
    gad_total = 0
    d7_total = 0
    slot_total = 0

    with conn.cursor() as cur:
        for stat_date in _iter_dates(START_DATE, REFERENCE_DATE):
            day_idx = (stat_date - START_DATE).days
            season = 1.0 + 0.14 * ((day_idx % 30) / 30.0) + (0.08 if stat_date.month >= 10 else 0.0)
            age_days = (REFERENCE_DATE - stat_date).days
            for p, cid, gid in ad_units:
                is_zero_cost = (
                    stat_date == ZERO_COST_DATE and p.project_id == ZERO_BOUNDARY_PROJECT_ID
                )
                ag_daily_cost_usd = 0.0
                ag_daily_imp = 0
                ag_daily_clicks = 0
                ag_daily_conv = 0.0

                for c_code, c_id, c_scale in CORE_COUNTRIES:
                    base_cost_usd = 48.0 * p.cost_scale * c_scale * season * rng.uniform(0.85, 1.18)
                    for net_code, net_share in NETWORKS:
                        if is_zero_cost:
                            cost_micros = 0
                            impressions = 0
                            clicks = 0
                            conversions = 0.0
                            conv_val = 0.0
                            all_conv_val = 0.0
                            ctr = 0.0
                            cpc_micros = 0
                            cpm_micros = 0
                            video_views = 0
                            vtc = 0.0
                        else:
                            cost_usd = round(base_cost_usd * net_share, 4)
                            cost_micros = int(cost_usd * 1_000_000)
                            cpm_usd = rng.uniform(3.2, 6.8) * c_scale
                            impressions = max(100, int((cost_usd / cpm_usd) * 1000))
                            ctr_ratio = rng.uniform(0.015, 0.042)
                            clicks = max(5, int(impressions * ctr_ratio))
                            cvr_ratio = rng.uniform(0.09, 0.22)
                            conversions = round(max(1.0, clicks * cvr_ratio), 2)
                            conv_val = round(cost_usd * rng.uniform(0.28, 0.56) * p.arppu_scale, 4)
                            all_conv_val = round(conv_val * rng.uniform(1.08, 1.25), 4)
                            ctr = round(clicks / impressions, 6)
                            cpc_micros = int(cost_micros / clicks)
                            cpm_micros = int((cost_micros / impressions) * 1000)
                            video_views = int(impressions * 0.35) if net_code == "8" else 0
                            vtc = round(conversions * 0.06, 2)
                            ag_daily_cost_usd += cost_usd
                            ag_daily_imp += impressions
                            ag_daily_clicks += clicks
                            ag_daily_conv += conversions

                        gad_batch.append(
                            (
                                p.project_id,
                                stat_date,
                                p.customer_id,
                                cid,
                                gid,
                                c_id,
                                net_code,
                                c_code,
                                impressions,
                                clicks,
                                cost_micros,
                                conversions,
                                conv_val,
                                all_conv_val,
                                ctr,
                                cpc_micros,
                                cpm_micros,
                                video_views,
                                vtc,
                                UPDATED_AT,
                            )
                        )

                        d7_vals: list[Any] = [
                            p.project_id,
                            stat_date,
                            p.customer_id,
                            cid,
                            gid,
                            c_id,
                            net_code,
                            c_code,
                        ]
                        cum_factor = 1.0
                        for d in range(8):
                            if is_zero_cost or d >= age_days:
                                d7_vals.append(0.0)
                                d7_vals.append(0.0)
                            else:
                                if d > 0:
                                    cum_factor += 0.09 / (d**0.5)
                                d7_vals.append(round(conv_val * cum_factor, 4))
                                d7_vals.append(round(all_conv_val * cum_factor, 4))
                        d7_vals.append(UPDATED_AT)
                        d7_batch.append(tuple(d7_vals))

                for net_code, slot_code, share in NETWORK_SLOTS:
                    if is_zero_cost:
                        s_imp = 0
                        s_clicks = 0
                        s_cost_micros = 0
                        s_conv = 0.0
                        s_conv_val = 0.0
                        s_ctr = 0.0
                        s_cpc = 0
                        s_cpm = 0
                        s_vtc = 0.0
                    else:
                        s_cost_usd = ag_daily_cost_usd * share
                        s_cost_micros = int(s_cost_usd * 1_000_000)
                        s_imp = max(10, int(ag_daily_imp * share))
                        s_clicks = max(1, int(ag_daily_clicks * share))
                        s_conv = round(ag_daily_conv * share, 2)
                        s_conv_val = round(s_cost_usd * 0.42 * p.arppu_scale, 4)
                        s_ctr = round(s_clicks / s_imp, 6)
                        s_cpc = int(s_cost_micros / s_clicks)
                        s_cpm = int((s_cost_micros / s_imp) * 1000)
                        s_vtc = round(s_conv * 0.05, 2)
                    slot_batch.append(
                        (
                            p.project_id,
                            stat_date,
                            p.customer_id,
                            cid,
                            gid,
                            net_code,
                            slot_code,
                            s_imp,
                            s_clicks,
                            s_cost_micros,
                            s_conv,
                            s_conv_val,
                            s_ctr,
                            s_cpc,
                            s_cpm,
                            s_vtc,
                            UPDATED_AT,
                        )
                    )

            if len(gad_batch) >= 2000:
                cur.executemany(gad_sql, gad_batch)
                gad_total += len(gad_batch)
                gad_batch.clear()
            if len(d7_batch) >= 2000:
                cur.executemany(d7_sql, d7_batch)
                d7_total += len(d7_batch)
                d7_batch.clear()
            if len(slot_batch) >= 2000:
                cur.executemany(slot_sql, slot_batch)
                slot_total += len(slot_batch)
                slot_batch.clear()

        if gad_batch:
            cur.executemany(gad_sql, gad_batch)
            gad_total += len(gad_batch)
        if d7_batch:
            cur.executemany(d7_sql, d7_batch)
            d7_total += len(d7_batch)
        if slot_batch:
            cur.executemany(slot_sql, slot_batch)
            slot_total += len(slot_batch)
    conn.commit()
    return {
        "google_ads_ad_group_country_daily": gad_total,
        "google_ads_ad_group_country_d7": d7_total,
        "google_ads_ad_group_slot_daily": slot_total,
    }


def _seed_ga4_tables(
    conn: pymysql.connections.Connection[Any],
    ad_units: Sequence[tuple[ProjectSpec, int, int]],
    seed: int,
) -> dict[str, int]:
    rng = random.Random(seed + 202)
    gnu_sql = (
        "INSERT INTO ga4_ad_group_new_user ("
        "project_id, property_id, first_session_date, campaign_id, ad_group_id, country_code, "
        "new_users, first_time_purchasers, publisher_ad_clicks, publisher_ad_impressions, "
        "total_ad_revenue, total_revenue, key_events_in_app_purchase, "
        "key_events_app_store_subscription_convert, key_events_app_store_subscription_renew, "
        "updated_at"
        ") VALUES (" + ", ".join(["%s"] * 16) + ")"
    )

    ltv_cols = [
        "project_id",
        "property_id",
        "first_session_date",
        "campaign_id",
        "ad_group_id",
        "country_code",
        "new_users",
    ]
    for d in range(180):
        ltv_cols.extend(
            (f"total_revenue_{d}", f"total_ad_revenue_{d}", f"taxed_purchase_revenue_{d}")
        )
    ltv_cols.append("updated_at")
    ltv_sql = (
        f"INSERT INTO ga4_ad_group_new_user_taxed_ltv ({', '.join(ltv_cols)}) "
        f"VALUES ({', '.join(['%s'] * len(ltv_cols))})"
    )

    left_cols = [
        "project_id",
        "property_id",
        "first_session_date",
        "campaign_id",
        "ad_group_id",
        "country_code",
        "new_users",
    ]
    left_cols.extend(f"active_users_{d}" for d in range(1, 181))
    left_cols.append("updated_at")
    left_sql = (
        f"INSERT INTO ga4_ad_group_new_user_left ({', '.join(left_cols)}) "
        f"VALUES ({', '.join(['%s'] * len(left_cols))})"
    )

    sub_cols = [
        "project_id",
        "property_id",
        "first_session_date",
        "campaign_id",
        "ad_group_id",
        "country_code",
    ]
    for d in range(31):
        sub_cols.extend(
            (
                f"key_events_in_app_purchase_{d}",
                f"key_events_app_store_subscription_convert_{d}",
                f"key_events_app_store_subscription_renew_{d}",
            )
        )
    sub_cols.append("updated_at")
    sub_sql = (
        f"INSERT INTO ga4_ad_group_new_user_subscription_ltv ({', '.join(sub_cols)}) "
        f"VALUES ({', '.join(['%s'] * len(sub_cols))})"
    )

    gnu_batch: list[tuple[Any, ...]] = []
    ltv_batch: list[tuple[Any, ...]] = []
    left_batch: list[tuple[Any, ...]] = []
    sub_batch: list[tuple[Any, ...]] = []
    gnu_total = 0
    ltv_total = 0
    left_total = 0
    sub_total = 0

    def _build_ltv_row(
        p: ProjectSpec,
        cohort_date: date,
        cid: int,
        gid: int,
        c_code: str,
        new_users: int,
        unit_arpu: float,
        age_days: int,
    ) -> tuple[Any, ...]:
        row: list[Any] = [
            p.project_id,
            int(p.property_id),
            cohort_date,
            cid,
            gid,
            c_code,
            new_users,
        ]
        if new_users == 0:
            row.extend([0.0] * 540)
        else:
            base = new_users * unit_arpu
            for d in range(180):
                if d >= age_days:
                    row.extend((0.0, 0.0, 0.0))
                else:
                    w = LTV_DAY_WEIGHTS[d]
                    ad_rev = round(base * w * 0.44, 4)
                    net_pur = round(base * w * 0.56, 4)
                    # Total revenue includes pre-tax purchase revenue (approx / 0.85) + ad revenue.
                    tot_rev = round(ad_rev + (net_pur / 0.85), 4)
                    row.extend((tot_rev, ad_rev, net_pur))
        row.append(UPDATED_AT)
        return tuple(row)

    with conn.cursor() as cur:
        for cohort_date in _iter_dates(START_DATE, REFERENCE_DATE):
            age_days = (REFERENCE_DATE - cohort_date).days
            for p, cid, gid in ad_units:
                is_zero_nu = (
                    cohort_date == ZERO_NEW_USER_DATE and p.project_id == ZERO_BOUNDARY_PROJECT_ID
                )
                for c_code, _c_id, c_scale in CORE_COUNTRIES:
                    if is_zero_nu:
                        nu = 0
                        ftp = 0
                        pub_imp = 0
                        pub_clicks = 0
                        ad_rev_0 = 0.0
                        tot_rev_0 = 0.0
                        iap_0 = 0.0
                        conv_0 = 0.0
                        renew_0 = 0.0
                    else:
                        nu = max(12, int(46 * p.cost_scale * c_scale * rng.uniform(0.8, 1.25)))
                        ftp = max(1, int(nu * rng.uniform(0.06, 0.14)))
                        pub_imp = int(nu * rng.uniform(7.5, 13.0))
                        pub_clicks = max(1, int(pub_imp * rng.uniform(0.025, 0.055)))
                        unit_arpu = rng.uniform(0.32, 0.65) * c_scale * p.arppu_scale
                        ad_rev_0 = round(nu * unit_arpu * LTV_DAY_WEIGHTS[0] * 0.44, 4)
                        pur_0 = round(nu * unit_arpu * LTV_DAY_WEIGHTS[0] * 0.56 / 0.85, 4)
                        tot_rev_0 = round(ad_rev_0 + pur_0, 4)
                        iap_0 = round(max(1.0, nu * rng.uniform(0.08, 0.16)), 2)
                        conv_0 = round(max(0.5, iap_0 * rng.uniform(0.35, 0.55)), 2)
                        renew_0 = round(max(0.2, conv_0 * rng.uniform(0.25, 0.45)), 2)
                    gnu_batch.append(
                        (
                            p.project_id,
                            int(p.property_id),
                            cohort_date,
                            cid,
                            gid,
                            c_code,
                            nu,
                            ftp,
                            pub_clicks,
                            pub_imp,
                            ad_rev_0,
                            tot_rev_0,
                            iap_0,
                            conv_0,
                            renew_0,
                            UPDATED_AT,
                        )
                    )
                    ltv_batch.append(
                        _build_ltv_row(
                            p,
                            cohort_date,
                            cid,
                            gid,
                            c_code,
                            nu,
                            0.0 if is_zero_nu else unit_arpu,
                            age_days,
                        )
                    )

                    left_row: list[Any] = [
                        p.project_id,
                        int(p.property_id),
                        cohort_date,
                        cid,
                        gid,
                        c_code,
                        nu,
                    ]
                    if nu == 0:
                        left_row.extend([0] * 180)
                    else:
                        prev_act = nu
                        for d in range(1, 181):
                            if d > 13 or d >= age_days:
                                left_row.append(0)
                            else:
                                act = max(1, min(prev_act, int(round(nu * RETENTION_RATES[d - 1]))))
                                left_row.append(act)
                                prev_act = act
                    left_row.append(UPDATED_AT)
                    left_batch.append(tuple(left_row))

                    sub_row: list[Any] = [
                        p.project_id,
                        int(p.property_id),
                        cohort_date,
                        cid,
                        gid,
                        c_code,
                    ]
                    if nu == 0:
                        sub_row.extend([0.0] * 93)
                    else:
                        for d in range(31):
                            if d == 30 or d >= age_days:
                                sub_row.extend((0.0, 0.0, 0.0))
                            else:
                                sw = SUB_DAY_WEIGHTS[d]
                                d_iap = round(max(0.05, nu * 0.28 * sw), 4)
                                d_conv = round(max(0.02, d_iap * 0.45), 4)
                                d_renew = round(max(0.01, d_conv * 0.35), 4)
                                sub_row.extend((d_iap, d_conv, d_renew))
                    sub_row.append(UPDATED_AT)
                    sub_batch.append(tuple(sub_row))

            # Pitfall 2: Natural traffic (campaign_id=0, ad_group_id=0) in gnu & taxed_ltv.
            for p in ACTIVE_PROJECTS:
                is_zero_nu = (
                    cohort_date == ZERO_NEW_USER_DATE and p.project_id == ZERO_BOUNDARY_PROJECT_ID
                )
                for c_code in NATURAL_COUNTRIES:
                    if is_zero_nu:
                        nu = 0
                        ftp = 0
                        pub_imp = 0
                        pub_clicks = 0
                        ad_rev_0 = 0.0
                        tot_rev_0 = 0.0
                        unit_arpu = 0.0
                    else:
                        nu = max(8, int(24 * p.cost_scale * rng.uniform(0.75, 1.25)))
                        ftp = max(1, int(nu * rng.uniform(0.05, 0.11)))
                        pub_imp = int(nu * rng.uniform(6.0, 10.5))
                        pub_clicks = max(1, int(pub_imp * rng.uniform(0.02, 0.05)))
                        unit_arpu = rng.uniform(0.28, 0.52) * p.arppu_scale
                        ad_rev_0 = round(nu * unit_arpu * LTV_DAY_WEIGHTS[0] * 0.44, 4)
                        pur_0 = round(nu * unit_arpu * LTV_DAY_WEIGHTS[0] * 0.56 / 0.85, 4)
                        tot_rev_0 = round(ad_rev_0 + pur_0, 4)
                    gnu_batch.append(
                        (
                            p.project_id,
                            int(p.property_id),
                            cohort_date,
                            0,
                            0,
                            c_code,
                            nu,
                            ftp,
                            pub_clicks,
                            pub_imp,
                            ad_rev_0,
                            tot_rev_0,
                            round(nu * 0.06, 2),
                            round(nu * 0.03, 2),
                            round(nu * 0.01, 2),
                            UPDATED_AT,
                        )
                    )
                    ltv_batch.append(
                        _build_ltv_row(
                            p,
                            cohort_date,
                            0,
                            0,
                            c_code,
                            nu,
                            unit_arpu,
                            age_days,
                        )
                    )

            if len(gnu_batch) >= 2000:
                cur.executemany(gnu_sql, gnu_batch)
                gnu_total += len(gnu_batch)
                gnu_batch.clear()
            if len(ltv_batch) >= 200:
                cur.executemany(ltv_sql, ltv_batch)
                ltv_total += len(ltv_batch)
                ltv_batch.clear()
            if len(left_batch) >= 500:
                cur.executemany(left_sql, left_batch)
                left_total += len(left_batch)
                left_batch.clear()
            if len(sub_batch) >= 500:
                cur.executemany(sub_sql, sub_batch)
                sub_total += len(sub_batch)
                sub_batch.clear()

        if gnu_batch:
            cur.executemany(gnu_sql, gnu_batch)
            gnu_total += len(gnu_batch)
        if ltv_batch:
            cur.executemany(ltv_sql, ltv_batch)
            ltv_total += len(ltv_batch)
        if left_batch:
            cur.executemany(left_sql, left_batch)
            left_total += len(left_batch)
        if sub_batch:
            cur.executemany(sub_sql, sub_batch)
            sub_total += len(sub_batch)
    conn.commit()
    return {
        "ga4_ad_group_new_user": gnu_total,
        "ga4_ad_group_new_user_taxed_ltv": ltv_total,
        "ga4_ad_group_new_user_left": left_total,
        "ga4_ad_group_new_user_subscription_ltv": sub_total,
    }


def _truncate_all(conn: pymysql.connections.Connection[Any]) -> None:
    with conn.cursor() as cur:
        for table in ALL_TABLES:
            cur.execute(f"TRUNCATE TABLE `{table}`")
    conn.commit()


def _analyze_all(conn: pymysql.connections.Connection[Any]) -> None:
    with conn.cursor() as cur:
        for table in ALL_TABLES:
            cur.execute(f"ANALYZE TABLE `{table}`")
            cur.fetchall()
    conn.commit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed 14-table investment_analysis MySQL warehouse."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=13306)
    parser.add_argument("--user", default="root")
    parser.add_argument("--database", default="tianji_bi")
    parser.add_argument(
        "--password-env",
        default="TEST_MYSQL_PASSWORD",
        help="Environment variable name holding the MySQL password.",
    )
    parser.add_argument("--seed", type=int, default=20261228)
    parser.add_argument("--truncate", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    password = os.environ.get(args.password_env, "")
    if not password:
        raise SystemExit(
            f"Missing MySQL password: set environment variable '{args.password_env}' first."
        )

    started = time.monotonic()
    conn = pymysql.connect(
        host=args.host,
        port=args.port,
        user=args.user,
        password=password,
        database=args.database,
        charset="utf8mb4",
        autocommit=False,
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SET unique_checks = 0")
            cur.execute("SET foreign_key_checks = 0")
        if args.truncate:
            _truncate_all(conn)
        ad_units = _seed_dimensions(conn)
        gad_counts = _seed_gad_and_d7(conn, ad_units, args.seed)
        ga4_counts = _seed_ga4_tables(conn, ad_units, args.seed)
        _analyze_all(conn)
    finally:
        with conn.cursor() as cur:
            cur.execute("SET unique_checks = 1")
            cur.execute("SET foreign_key_checks = 1")
        conn.commit()
        conn.close()

    elapsed = time.monotonic() - started
    counts = {**gad_counts, **ga4_counts}
    fact_sum = sum(counts.values())
    print(f"Seeded 14 tables in {elapsed:.1f}s (fact rows={fact_sum:,}, seed={args.seed})")
    for tbl, cnt in counts.items():
        print(f"  {tbl}: {cnt:,}")


if __name__ == "__main__":
    main()
