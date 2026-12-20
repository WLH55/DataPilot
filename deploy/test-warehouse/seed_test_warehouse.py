"""Deterministic synthetic data generator and seeder for DataPilot test warehouse.

Generates 100% synthetic (non-production) fixture data for all 26 MySQL tables and
4 Apache Doris tables under ``tianji_bi``, strictly aligned with the IDs, date slices,
and business pitfalls tested by the 60 eval cases in ``evals/datasets/``.

Usage:
    # 1. Init schemas + seed both Docker MySQL and Docker Doris (default)
    uv run --with pymysql python deploy/test-warehouse/seed_test_warehouse.py --truncate

    # 2. Seed only MySQL or only Doris
    uv run --with pymysql python deploy/test-warehouse/seed_test_warehouse.py --mysql-only
    uv run --with pymysql python deploy/test-warehouse/seed_test_warehouse.py --doris-only

    # 3. Export plain SQL seed files without connecting to any DB
    python deploy/test-warehouse/seed_test_warehouse.py --dump-sql ./tmp_seed_sql
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import time
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
MYSQL_SCHEMA_PATH = BASE_DIR / "schema" / "mysql" / "01_tianji_bi_schema.sql"
DORIS_SCHEMA_PATH = BASE_DIR / "schema" / "doris" / "01_tianji_bi_schema.sql"
DEFAULT_SEED = 20261218
BATCH_SIZE = 500

COUNTRIES: tuple[tuple[int, str, str, float], ...] = (
    (2360, "ID", "Indonesia", 3.2),
    (2484, "MX", "Mexico", 1.1),
    (2458, "MY", "Malaysia", 0.9),
    (2710, "ZA", "South Africa", 0.8),
    (2792, "TR", "Turkiye", 0.75),
    (2170, "CO", "Colombia", 0.65),
    (2566, "NG", "Nigeria", 0.55),
    (2764, "TH", "Thailand", 0.48),
    (2144, "LK", "Sri Lanka", 0.42),
    (2398, "KZ", "Kazakhstan", 0.36),
    (2356, "IN", "India", 1.3),
    (2076, "BR", "Brazil", 0.95),
    (2840, "US", "United States", 0.85),
)

DIM_ENUMS: tuple[tuple[str, str, int, str, str], ...] = (
    ("google", "ad_network_type", 0, "UNSPECIFIED", "未指定"),
    ("google", "ad_network_type", 1, "UNKNOWN", "未知"),
    ("google", "ad_network_type", 2, "SEARCH", "Google Search"),
    ("google", "ad_network_type", 3, "SEARCH_PARTNERS", "搜索合作伙伴"),
    ("google", "ad_network_type", 4, "CONTENT", "展示广告网络"),
    ("google", "ad_network_type", 7, "MIXED", "跨广告网络"),
    ("google", "ad_network_type", 8, "YOUTUBE", "YouTube"),
    ("google", "ad_network_type", 9, "GOOGLE_TV", "Google TV"),
    ("google", "ad_network_type", 10, "GOOGLE_OWNED_CHANNELS", "Google自有渠道"),
    ("google", "ad_network_type", 11, "GMAIL", "Gmail"),
    ("google", "ad_network_type", 12, "DISCOVER", "探索"),
    ("google", "ad_network_type", 13, "MAPS", "Google地图"),
    ("google", "slot", 0, "UNSPECIFIED", "未指定"),
    ("google", "slot", 1, "UNKNOWN", "未知（通常是API版本问题）"),
    ("google", "slot", 2, "SEARCH_SIDE", "Google搜索网络：侧边（已较少见）"),
    ("google", "slot", 3, "SEARCH_TOP", "Google搜索网络：顶部（搜索结果页最显眼位置）"),
    ("google", "slot", 4, "SEARCH_OTHER", "Google搜索网络：其他（如搜索结果底部）"),
    ("google", "slot", 5, "CONTENT", "Google展示广告网络（即GDN）"),
    ("google", "slot", 6, "SEARCH_PARTNER_TOP", "搜索合作伙伴：顶部"),
    ("google", "slot", 7, "SEARCH_PARTNER_OTHER", "搜索合作伙伴：其他"),
    ("google", "slot", 8, "MIXED", "跨网络（流量混合，无法归为单一网络）"),
)

ASSET_TAGS: tuple[tuple[int, int, int, str, int], ...] = (
    (101, 0, 1, "创意主题", 0),
    (102, 101, 1, "A6B1", 1),
    (103, 101, 1, "A13B8", 1),
    (111, 101, 1, "A9", 0),
    (119, 101, 1, "A11", 0),
    (125, 101, 1, "I1", 0),
    (132, 101, 1, "A8", 0),
    (133, 101, 1, "A12", 0),
    (138, 101, 1, "对比图拓展", 0),
    (139, 101, 1, "强调安全和隐私", 0),
)

FIREBASE_PLACEMENTS: tuple[tuple[str, str, int, str, float], ...] = (
    ("Adaptive_MainBottom", "37740", 37740, "WhatsRecovery_Adaptive_B_All", 0.36),
    ("Adaptive_ChatDetailBottom", "37740", 37740, "WhatsRecovery_Adaptive_B_All", 0.08),
    ("Inter_Enter", "59383", 59383, "WhatsRecovery_Inter_UV_Enter", 0.18),
    ("Inter_ChatDetail", "75940", 75940, "WhatsRecovery_Inter_UV_Other", 0.12),
    ("Inter_ClickTab", "75940", 75940, "WhatsRecovery_Inter_UV_Other", 0.09),
    ("Inter_ExitPremium", "75940", 75940, "WhatsRecovery_Inter_UV_Other", 0.06),
    ("Inter_ExitStatusDetail", "75940", 75940, "WhatsRecovery_Inter_UV_Other", 0.05),
    ("OpenAd_Switch", "98232", 98232, "WhatsRecovery_Openad_B_Switch", 0.06),
)

DEVICE_BRANDS: tuple[tuple[str, float], ...] = (
    ("Xiaomi", 0.24),
    ("Samsung", 0.22),
    ("Vivo", 0.14),
    ("OPPO", 0.11),
    ("Realme", 0.08),
    ("Tecno", 0.07),
    ("Infinix", 0.05),
    ("Motorola", 0.04),
    ("Honor", 0.03),
    ("POCO", 0.02),
)

DEVICE_MODELS: tuple[str, ...] = (
    "M2006C3LI",
    "SM-A145F",
    "V2204",
    "CPH2477",
    "RMX3630",
    "TECNO KG5k",
    "X6831",
    "moto g22",
    "Redmi 12C",
    "SM-A042F",
    "220333QAG",
    "CPH2387",
)


@dataclass(frozen=True)
class SeedBundle:
    mysql: dict[str, list[dict[str, Any]]]
    doris: dict[str, list[dict[str, Any]]]


def _date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _date_to_int(d: date) -> int:
    return int(d.strftime("%Y%m%d"))


def _r2(val: float) -> Decimal:
    return Decimal(f"{val:.2f}")


def _r6(val: float) -> Decimal:
    return Decimal(f"{val:.6f}")


def _split_exact_int(total: int, weights: list[float]) -> list[int]:
    """Deterministically split an integer total across buckets so sum(parts) == total."""
    if not weights:
        return []
    weight_sum = sum(weights)
    if weight_sum <= 0:
        base, rem = divmod(total, len(weights))
        return [base + (1 if idx < rem else 0) for idx in range(len(weights))]
    raw = [total * (w / weight_sum) for w in weights]
    parts = [int(x) for x in raw]
    remainder = total - sum(parts)
    if remainder > 0:
        order = sorted(
            range(len(weights)), key=lambda i: (raw[i] - parts[i], weights[i]), reverse=True
        )
        for idx in order[:remainder]:
            parts[idx] += 1
    elif remainder < 0:
        order = sorted(
            range(len(weights)), key=lambda i: (parts[i] - raw[i], -weights[i]), reverse=True
        )
        for idx in order[:-remainder]:
            parts[idx] -= 1
    return parts


def _split_exact_decimal6(total: Decimal, weights: list[float]) -> list[Decimal]:
    """Deterministically split a 6-decimal-place Decimal so sum(parts) == total."""
    scaled_total = int((total * Decimal("1000000")).to_integral_value())
    scaled_parts = _split_exact_int(scaled_total, weights)
    return [Decimal(p) / Decimal("1000000") for p in scaled_parts]


def _build_doris_tables(rng: random.Random) -> dict[str, list[dict[str, Any]]]:
    country_rows = [
        {
            "country_id": cid,
            "id": cid,
            "country_code": code,
            "country_name": name,
            "target_type": "Country",
            "canonical_name": name,
            "parent_geo_target": "",
            "status": "Active",
            "add_time": "2026-01-01 00:00:00",
            "update_time": "2026-01-01 00:00:00",
        }
        for cid, code, name, _ in COUNTRIES
    ]

    # Generate 2 active projects x 10 continuous days (2026-12-08..2026-12-17, covering 7d window)
    # x 24 hours FIRST, then derive exact micro-unit-reconciled daily country rows.
    realtime_projects: tuple[
        tuple[int, int, str, int, str, tuple[tuple[int, str, float], ...], float], ...
    ] = (
        (
            5,
            4052355625,
            "Test_Google_Ads_P5",
            23430389989,
            "vv05-Whats Recovery_WW_3.0_Whole_260105",
            ((190001, "AG_Broad_01", 0.65), (190002, "AG_Retarget_02", 0.35)),
            1.00,
        ),
        (
            9,
            8524908472,
            "Test_Google_Ads_P9",
            23406923438,
            "vv05 Video Downloader_ww_3.0_aro_1229",
            ((290001, "AG_VD_Broad_01", 0.62), (290002, "AG_VD_Retarget_02", 0.38)),
            0.48,
        ),
    )
    rt_countries = COUNTRIES[:10]
    rt_networks = ((2, 0.50), (8, 0.42), (4, 0.05), (3, 0.03))
    rt_dates = _date_range(date(2026, 12, 8), date(2026, 12, 17))
    # Deterministic day trend (visible spend surge on 2026-12-17 vs 12-16 for alert-style evals)
    day_multipliers = {
        "2026-12-08": 0.92,
        "2026-12-09": 0.96,
        "2026-12-10": 1.01,
        "2026-12-11": 0.98,
        "2026-12-12": 1.04,
        "2026-12-13": 1.07,
        "2026-12-14": 1.00,
        "2026-12-15": 1.03,
        "2026-12-16": 0.95,
        "2026-12-17": 1.22,
    }

    realtime_hourly: list[dict[str, Any]] = []
    realtime_daily: list[dict[str, Any]] = []
    for d in rt_dates:
        ds = d.isoformat()
        day_mult = day_multipliers[ds]
        for pid, cust_id, cust_name, camp_id, camp_name, ad_groups, proj_scale in realtime_projects:
            for ag_id, ag_name, ag_factor in ad_groups:
                for net_id, nweight in rt_networks:
                    day_cost_micros = 0
                    day_impressions = 0
                    day_clicks = 0
                    day_interactions = 0
                    day_conversions = Decimal("0.000000")
                    day_conv_val = Decimal("0.000000")

                    for hour in range(24):
                        if 18 <= hour <= 22:
                            hour_curve = 1.45
                        elif 10 <= hour <= 17:
                            hour_curve = 1.05
                        elif 7 <= hour <= 9:
                            hour_curve = 0.80
                        else:
                            hour_curve = 0.45
                        cost_yuan = (
                            75.0
                            * proj_scale
                            * day_mult
                            * ag_factor
                            * nweight
                            * hour_curve
                            * rng.uniform(0.88, 1.14)
                        )
                        cost_micros = max(100_000, int(round(cost_yuan * 1_000_000)))
                        impressions = max(40, int(cost_yuan * rng.uniform(115, 165)))
                        clicks = max(2, int(impressions * rng.uniform(0.010, 0.022)))
                        interactions = max(clicks, int(impressions * rng.uniform(0.06, 0.17)))
                        conversions = _r6(clicks * rng.uniform(0.28, 0.44) + 0.05)
                        conv_val = _r6(cost_yuan * rng.uniform(0.10, 0.32))

                        day_cost_micros += cost_micros
                        day_impressions += impressions
                        day_clicks += clicks
                        day_interactions += interactions
                        day_conversions += conversions
                        day_conv_val += conv_val

                        realtime_hourly.append(
                            {
                                "stat_date": ds,
                                "project_id": pid,
                                "customer_id": cust_id,
                                "campaign_id": camp_id,
                                "ad_group_id": ag_id,
                                "stat_hour": hour,
                                "ad_network_type": net_id,
                                "customer_name": cust_name,
                                "campaign_name": camp_name,
                                "ad_group_name": ag_name,
                                "currency_code": "HKD",
                                "account_time_zone": "Asia/Hong_Kong",
                                "cost_micros": cost_micros,
                                "impressions": impressions,
                                "clicks": clicks,
                                "conversions": conversions,
                                "all_conversions_value": conv_val,
                                "interactions": interactions,
                                "batch_id": f"seed_{d.strftime('%Y%m%d')}_{hour:02d}",
                                "run_id": 1002,
                                "published_at": f"{ds} {hour:02d}:50:00.000000",
                            }
                        )

                    # Deterministically split exact 24h totals across 10 countries so
                    # SUM(hourly) == SUM(daily) down to the single micro-unit!
                    c_weights = [cw * rng.uniform(0.92, 1.08) for _, _, _, cw in rt_countries]
                    c_costs = _split_exact_int(day_cost_micros, c_weights)
                    c_imps = _split_exact_int(day_impressions, c_weights)
                    c_clks = _split_exact_int(day_clicks, c_weights)
                    c_ints = _split_exact_int(day_interactions, c_weights)
                    c_convs = _split_exact_decimal6(day_conversions, c_weights)
                    c_vals = _split_exact_decimal6(day_conv_val, c_weights)

                    for idx, (cid, ccode, cname, _) in enumerate(rt_countries):
                        realtime_daily.append(
                            {
                                "stat_date": ds,
                                "project_id": pid,
                                "customer_id": cust_id,
                                "campaign_id": camp_id,
                                "ad_group_id": ag_id,
                                "country_criterion_id": cid,
                                "ad_network_type": net_id,
                                "customer_name": cust_name,
                                "campaign_name": camp_name,
                                "ad_group_name": ag_name,
                                "currency_code": "HKD",
                                "account_time_zone": "Asia/Hong_Kong",
                                "cost_micros": c_costs[idx],
                                "impressions": c_imps[idx],
                                "clicks": c_clks[idx],
                                "conversions": c_convs[idx],
                                "all_conversions_value": c_vals[idx],
                                "interactions": c_ints[idx],
                                "batch_id": f"seed_{d.strftime('%Y%m%d')}",
                                "run_id": 1001,
                                "published_at": f"{ds} 23:55:00.000000",
                                "country_code": ccode,
                                "country_name": cname,
                            }
                        )

    # 20 synthetic materials across asset_type (2=video, 4=image, 5=text), 5 designers, 6 planners
    material_specs: list[tuple[str, int, str, str, list[int], float]] = [
        ("20260401_P_Tana_Video_01_A6B1.mp4", 2, "Tana", "Tana", [102, 111], 2.4),
        ("20260415_P_Red_Tana_Video_02_A6B1.mp4", 2, "Tana", "Red", [102, 139], 1.9),
        ("20260510_P_Tiger_Video_03_A13B8.mp4", 2, "Tiger", "Tiger", [103, 133], 1.7),
        ("20260602_P_Tony_Video_04_A9.mp4", 2, "Tony", "Tony", [111, 132], 1.4),
        ("20260618_P_Tana_Video_05_A13B8.mp4", 2, "Tana", "Tana", [103, 125], 1.2),
        ("20260705_P_Donna_Video_06_A11.mp4", 2, "Donna", "Donna", [119, 138], 0.9),
        ("20260520_P_Tana_Img_01_Privacy.png", 4, "Tana", "Tana", [139, 138], 1.1),
        ("20260612_P_Tiger_Img_02_Compare.png", 4, "Tiger", "Tiger", [138, 125], 0.85),
        ("20260701_P_Tony_Img_03_A8.png", 4, "Tony", "Tony", [132, 111], 0.78),
        ("20260719_P_Donna_Img_04_A12.png", 4, "Donna", "Donna", [133, 139], 0.72),
        ("20260803_P_Tana_Img_05_A11.png", 4, "Tana", "Red", [119, 139], 0.65),
        ("20260822_P_Donna_Img_06_I1.png", 4, "Donna", "Donna", [125], 0.55),
        ("Restore Deleted WhatsApp Chats", 5, "mson", "mson", [139], 2.8),
        ("Recover Lost Messages Instantly", 5, "mson", "mson", [139, 138], 2.2),
        ("Safe Chat Backup & Recovery", 5, "mson", "mson", [139, 132], 1.9),
        ("View Deleted Photos Easily", 5, "mson", "mson", [138], 1.6),
        ("Fast Message Restore Tool", 5, "mson", "mson", [111, 133], 1.3),
        ("Privacy First Chat Recovery", 5, "mson", "mson", [139, 119], 1.1),
    ]
    mat_dates: list[date] = (
        [date(2026, 7, d) for d in (2, 8, 15, 22, 28)]
        + [date(2026, 8, d) for d in (3, 10, 17, 24, 30)]
        + [date(2026, 9, d) for d in (2, 9, 16, 23, 29)]
        + [date(2026, 10, d) for d in (3, 10, 17, 24, 30)]
        + [date(2026, 11, d) for d in range(1, 31, 2)]
        + [date(2026, 12, d) for d in (1, 3, 5, 8, 10)]
    )
    material_rows: list[dict[str, Any]] = []
    for name, atype, designer, planner, tags, weight in material_specs:
        mid = hashlib.md5(name.encode("utf-8")).hexdigest()
        for d in mat_dates:
            for net_id, nweight in ((2, 0.55), (8, 0.45)):
                cost_yuan = 95.0 * weight * nweight * rng.uniform(0.75, 1.30)
                impressions = max(200, int(cost_yuan * rng.uniform(130, 210)))
                clicks = max(5, int(impressions * rng.uniform(0.008, 0.018)))
                installs = round(clicks * rng.uniform(0.28, 0.48), 2)
                conversions = round(installs * rng.uniform(0.85, 1.05), 2)
                # Mirror dev: all_conversions_value non-zero starting 2026-11
                acv = (
                    round(cost_yuan * rng.uniform(0.18, 0.45), 4) if d >= date(2026, 11, 1) else 0.0
                )
                material_rows.append(
                    {
                        "stat_date": d.isoformat(),
                        "material_id": mid,
                        "project_id": 5,
                        "customer_id": 4052355625,
                        "ad_network_type": net_id,
                        "material_name": name,
                        "platform": "google_ads",
                        "asset_type": atype,
                        "image_url": f"https://example.invalid/img/{mid}.png"
                        if atype == 4
                        else None,
                        "youtube_video_id": f"yt_{mid[:8]}" if atype == 2 else None,
                        "text_content": name if atype == 5 else None,
                        "first_cost_date": "2026-07-01",
                        "designer": designer,
                        "planner": planner,
                        "production_date": "2026-06-25",
                        "tag_ids": list(tags),
                        "cost_micros": int(round(cost_yuan * 1_000_000)),
                        "impressions": impressions,
                        "clicks": clicks,
                        "conversions": _r6(conversions),
                        "all_conversions": _r6(conversions),
                        "all_conversions_value": _r6(acv),
                        "installs": _r6(installs),
                        "batch_ids": [f"batch_{d.strftime('%Y%m')}"],
                    }
                )

    return {
        "country_info": country_rows,
        "ads_google_ads_realtime_daily": realtime_daily,
        "ads_google_ads_realtime_hourly": realtime_hourly,
        "mv_ads_material_performance": material_rows,
    }


def _build_mysql_tables(rng: random.Random) -> dict[str, list[dict[str, Any]]]:
    projects = [
        {
            "id": 3,
            "property_name": "(测试)vv05-WhatsWeb",
            "project_type": 1,
            "account": "dev_acc_01",
            "online_time": "2025-06-01 00:00:00",
            "category": "Tools",
            "package_id": "com.demo.whatsweb",
            "business": "tools",
            "property_id": "306422963",
            "platform": "android",
            "ga_secret_file_name": "placeholder_ga_p3.json",
            "admob_secret_file_name": "placeholder_admob_p3.json",
            "ads_secret_file_name": "placeholder_ads_p3.json",
            "ads_yaml_file_name": "placeholder_ads_p3.yaml",
            "bq_secret_file_name": "placeholder_bq_p3.json",
            "ads": json.dumps({"mode": "synthetic_fixture"}),
            "status": 0,
            "buyer_tag": "tt",
            "add_time": "2026-01-01 00:00:00",
        },
        {
            "id": 5,
            "property_name": "(正式·dev)vv05-WhatsRecovery-",
            "project_type": 1,
            "account": "dev_acc_01",
            "online_time": "2025-08-01 00:00:00",
            "category": "Tools",
            "package_id": "com.demo.whatsrecovery",
            "business": "tools",
            "property_id": "291869580",
            "platform": "android",
            "ga_secret_file_name": "placeholder_ga_p5.json",
            "admob_secret_file_name": "placeholder_admob_p5.json",
            "ads_secret_file_name": "placeholder_ads_p5.json",
            "ads_yaml_file_name": "placeholder_ads_p5.yaml",
            "bq_secret_file_name": "placeholder_bq_p5.json",
            "ads": json.dumps({"mode": "synthetic_fixture"}),
            "status": 0,
            "buyer_tag": "latha",
            "add_time": "2026-01-01 00:00:00",
        },
        {
            "id": 9,
            "property_name": "(正式·local)vv05-VideoDownloader",
            "project_type": 1,
            "account": "dev_acc_02",
            "online_time": "2025-10-01 00:00:00",
            "category": "Tools",
            "package_id": "com.demo.videodownloader",
            "business": "tools",
            "property_id": "465939616",
            "platform": "android",
            "ga_secret_file_name": "placeholder_ga_p9.json",
            "admob_secret_file_name": "placeholder_admob_p9.json",
            "ads_secret_file_name": "placeholder_ads_p9.json",
            "ads_yaml_file_name": "placeholder_ads_p9.yaml",
            "bq_secret_file_name": "placeholder_bq_p9.json",
            "ads": json.dumps({"mode": "synthetic_fixture"}),
            "status": 0,
            "buyer_tag": "zephyr",
            "add_time": "2026-01-01 00:00:00",
        },
    ]

    country_rows = [
        {
            "country_id": cid,
            "country_code": code,
            "country_name": name,
            "target_type": "Country",
            "canonical_name": name,
            "parent_geo_target": "",
            "status": "Active",
            "add_time": "2026-01-01 00:00:00",
        }
        for cid, code, name, _ in COUNTRIES
    ]
    # Add 2 sub-region rows with non-empty parent_geo_target to test parent_geo_target = '' filter
    country_rows.extend(
        [
            {
                "country_id": 1007716,
                "country_code": "ID",
                "country_name": "Jakarta",
                "target_type": "City",
                "canonical_name": "Jakarta,Indonesia",
                "parent_geo_target": "2360",
                "status": "Active",
                "add_time": "2026-01-01 00:00:00",
            },
            {
                "country_id": 1023191,
                "country_code": "US",
                "country_name": "New York",
                "target_type": "City",
                "canonical_name": "New York,United States",
                "parent_geo_target": "2840",
                "status": "Active",
                "add_time": "2026-01-01 00:00:00",
            },
        ]
    )

    dim_enums = [
        {
            "platform": plat,
            "enum_type": etype,
            "enum_num": enum_num,
            "enum_code": ecode,
            "enum_name": ename,
        }
        for plat, etype, enum_num, ecode, ename in DIM_ENUMS
    ]

    # Standardized decimal-ratio target_roi covering July/Aug and full 3-month window (2026-09..11)
    target_rois = [
        {
            "project_id": 5,
            "project_name": "(正式·dev)vv05-WhatsRecovery-",
            "uid": 10,
            "target_roi": _r6(0.30),
            "target_daily_cost": _r6(200.0),
            "goal_roi": _r6(0.40),
            "effective_start_date": "2026-07-01",
            "effective_end_date": "2026-12-31",
        },
        {
            "project_id": 9,
            "project_name": "(正式·local)vv05-VideoDownloader",
            "uid": 6,
            "target_roi": _r6(0.33),
            "target_daily_cost": _r6(85.0),
            "goal_roi": _r6(0.42),
            "effective_start_date": "2026-07-01",
            "effective_end_date": "2026-12-31",
        },
    ]

    asset_tags = [
        {
            "id": tid,
            "parent_id": pid,
            "scope": scope,
            "name": name,
            "raw_name": name if pid != 0 else None,
            "is_deleted": deleted,
        }
        for tid, pid, scope, name, deleted in ASSET_TAGS
    ]

    customer_accounts = [
        {
            "project_id": 5,
            "manager_customer_id": 9000000001,
            "customer_id": 4052355625,
            "customer_name": "customers/4052355625",
            "descriptive_name": "Test_P5_Ads_Account",
            "currency_code": "HKD",
            "time_zone": "Asia/Hong_Kong",
            "status": 2,
            "is_test_account": 1,
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "manager_customer_id": 9000000001,
            "customer_id": 8524908472,
            "customer_name": "customers/8524908472",
            "descriptive_name": "Test_P9_Ads_Account",
            "currency_code": "HKD",
            "time_zone": "Asia/Hong_Kong",
            "status": 2,
            "is_test_account": 1,
            "updated_at": "2026-12-01 00:00:00",
        },
    ]

    account_mappings = [
        {
            "uid": 1,
            "uname": "tester_a",
            "name": "测试投手A",
            "project_id": 5,
            "customer_id": 4052355625,
            "manager_customer_id": 9000000001,
            "descriptive_name": "Test_P5_Ads_Account",
            "remark": "synthetic",
        },
        {
            "uid": 2,
            "uname": "tester_b",
            "name": "测试投手B",
            "project_id": 9,
            "customer_id": 8524908472,
            "manager_customer_id": 9000000001,
            "descriptive_name": "Test_P9_Ads_Account",
            "remark": "synthetic",
        },
    ]

    campaigns = [
        {
            "project_id": 5,
            "campaign_id": 23430389989,
            "customer_id": 4052355625,
            "campaign_name": "vv05-Whats Recovery_WW_3.0_Whole_260105",
            "channel_type": "MULTI_CHANNEL",
            "bidding_strategy_type": "TARGET_ROAS",
            "status": 2,
            "serving_status": "SERVING",
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "campaign_id": 23406923438,
            "customer_id": 8524908472,
            "campaign_name": "vv05 Video Downloader_ww_3.0_aro_1229",
            "channel_type": "MULTI_CHANNEL",
            "bidding_strategy_type": "TARGET_ROAS",
            "status": 2,
            "serving_status": "SERVING",
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "campaign_id": 24030568471,
            "customer_id": 8524908472,
            "campaign_name": "vv05 Video Downloader_IN_1.0",
            "channel_type": "MULTI_CHANNEL",
            "bidding_strategy_type": "TARGET_CPA",
            "status": 2,
            "serving_status": "SERVING",
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "campaign_id": 24003523419,
            "customer_id": 8524908472,
            "campaign_name": "vv05 Video Downloader_ww_3.0_aro_0707",
            "channel_type": "MULTI_CHANNEL",
            "bidding_strategy_type": "TARGET_ROAS",
            "status": 2,
            "serving_status": "SERVING",
            "updated_at": "2026-12-01 00:00:00",
        },
    ]

    ad_groups = [
        {
            "project_id": 5,
            "ad_group_id": 50001,
            "campaign_id": 23430389989,
            "customer_id": 4052355625,
            "ad_group_name": "P5_AG_Main",
            "ad_group_type": "APP_ENGAGEMENT",
            "cpc_bid_micros": 150000,
            "status": 2,
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "ad_group_id": 90001,
            "campaign_id": 23406923438,
            "customer_id": 8524908472,
            "ad_group_name": "P9_AG_WW_1",
            "ad_group_type": "APP_ENGAGEMENT",
            "cpc_bid_micros": 120000,
            "status": 2,
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "ad_group_id": 90002,
            "campaign_id": 24030568471,
            "customer_id": 8524908472,
            "ad_group_name": "P9_AG_IN_1",
            "ad_group_type": "APP_ENGAGEMENT",
            "cpc_bid_micros": 100000,
            "status": 2,
            "updated_at": "2026-12-01 00:00:00",
        },
        {
            "project_id": 9,
            "ad_group_id": 90003,
            "campaign_id": 24003523419,
            "customer_id": 8524908472,
            "ad_group_name": "P9_AG_WW_2",
            "ad_group_type": "APP_ENGAGEMENT",
            "cpc_bid_micros": 100000,
            "status": 2,
            "updated_at": "2026-12-01 00:00:00",
        },
    ]

    gad_daily: list[dict[str, Any]] = []
    gad_d7: list[dict[str, Any]] = []
    gnu_rows: list[dict[str, Any]] = []
    ltv_rows: list[dict[str, Any]] = []
    left_rows: list[dict[str, Any]] = []
    sub_rows: list[dict[str, Any]] = []

    # 1) Core Paid + Natural cohort window: 2026-07-28 ~ 2026-08-03 (Projects 5 & 9)
    # Intentionally emit 3 ad_network_type rows per 5-key bridge to test Bridge dedup (3x fanout!)
    core_countries = [
        c for c in COUNTRIES if c[1] in ("ID", "IN", "BR", "MX", "TR", "US", "MY", "ZA", "CO", "TH")
    ]
    paid_units: list[tuple[int, int, int, int, int, float]] = [
        (5, 291869580, 4052355625, 23430389989, 50001, 1.0),
        (9, 465939616, 8524908472, 23406923438, 90001, 0.25),
        (9, 465939616, 8524908472, 24030568471, 90002, 0.08),
        (9, 465939616, 8524908472, 24003523419, 90003, 0.04),
    ]
    for d in _date_range(date(2026, 7, 28), date(2026, 8, 3)):
        ds = d.isoformat()
        for pid, prop_id, cust_id, camp_id, ag_id, pscale in paid_units:
            for cid, ccode, _, cweight in core_countries:
                bridge_cost_yuan = 0.0
                for net_str, nshare in (("2", 0.48), ("8", 0.37), ("4", 0.15)):
                    cost_yuan = 62.0 * pscale * cweight * nshare * rng.uniform(0.85, 1.15)
                    bridge_cost_yuan += cost_yuan
                    imp = max(120, int(cost_yuan * rng.uniform(90, 145)))
                    clk = max(4, int(imp * rng.uniform(0.022, 0.042)))
                    conv = round(clk * rng.uniform(0.25, 0.40), 6)
                    acv0 = round(cost_yuan * rng.uniform(0.05, 0.14), 6)
                    acv6 = round(acv0 + cost_yuan * rng.uniform(0.18, 0.42), 6)
                    gad_daily.append(
                        {
                            "project_id": pid,
                            "stat_date": ds,
                            "customer_id": cust_id,
                            "campaign_id": camp_id,
                            "ad_group_id": ag_id,
                            "country_criterion_id": cid,
                            "ad_network_type": net_str,
                            "country_code": ccode,
                            "impressions": imp,
                            "clicks": clk,
                            "cost_micros": int(round(cost_yuan * 1_000_000)),
                            "conversions": _r6(conv),
                            "conversions_value": _r6(acv0),
                            "all_conversions_value": _r6(acv6),
                            "ctr": _r6(clk / imp),
                            "cpc_micros": int(round(cost_yuan * 1_000_000 / clk)),
                            "cpm_micros": int(round(cost_yuan * 1_000_000 * 1000 / imp)),
                            "video_views": int(imp * 0.2),
                            "view_through_conversions": _r6(conv * 0.05),
                        }
                    )
                    gad_d7.append(
                        {
                            "project_id": pid,
                            "stat_date": ds,
                            "customer_id": cust_id,
                            "campaign_id": camp_id,
                            "ad_group_id": ag_id,
                            "country_criterion_id": cid,
                            "ad_network_type": net_str,
                            "country_code": ccode,
                            "conversions_value_0": _r6(acv0 * 0.9),
                            "all_conversions_value_0": _r6(acv0),
                            "conversions_value_6": _r6(acv6 * 0.9),
                            "all_conversions_value_6": _r6(acv6),
                        }
                    )

                new_u = max(3, int(bridge_cost_yuan * rng.uniform(0.65, 1.35)))
                payers = max(1, int(new_u * rng.uniform(0.03, 0.08)))
                ad_imp = int(new_u * rng.uniform(3.2, 6.8))
                ad_clk = max(1, int(ad_imp * rng.uniform(0.04, 0.09)))
                d0_ad = round(bridge_cost_yuan * rng.uniform(0.08, 0.18), 6)
                d0_iap = round(bridge_cost_yuan * rng.uniform(0.03, 0.12), 6)
                gnu_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": camp_id,
                        "ad_group_id": ag_id,
                        "country_code": ccode,
                        "new_users": new_u,
                        "first_time_purchasers": payers,
                        "publisher_ad_clicks": ad_clk,
                        "publisher_ad_impressions": ad_imp,
                        "total_ad_revenue": _r6(d0_ad * 1.8),
                        "total_revenue": _r6((d0_ad + d0_iap) * 1.9),
                        "key_events_in_app_purchase": _r6(payers * 1.1),
                        "key_events_app_store_subscription_convert": _r6(payers * 0.25),
                        "key_events_app_store_subscription_renew": _r6(payers * 0.10),
                    }
                )
                ltv_row: dict[str, Any] = {
                    "project_id": pid,
                    "property_id": prop_id,
                    "first_session_date": ds,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "country_code": ccode,
                    "new_users": new_u,
                }
                for day_i in range(7):
                    decay = 1.0 if day_i == 0 else 0.22 / day_i
                    ad_i = round(d0_ad * decay, 6)
                    iap_i = round(d0_iap * decay, 6)
                    ltv_row[f"total_ad_revenue_{day_i}"] = _r6(ad_i)
                    ltv_row[f"taxed_purchase_revenue_{day_i}"] = _r6(iap_i)
                    ltv_row[f"total_revenue_{day_i}"] = _r6(ad_i + iap_i * 1.15)
                ltv_rows.append(ltv_row)

                left_row: dict[str, Any] = {
                    "project_id": pid,
                    "property_id": prop_id,
                    "first_session_date": ds,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "country_code": ccode,
                    "new_users": new_u,
                }
                for day_k in range(1, 14):
                    left_row[f"active_users_{day_k}"] = max(0, int(new_u * (0.32 / (day_k**0.65))))
                left_rows.append(left_row)

                iap_total = max(1, int(new_u * rng.uniform(0.05, 0.09)))
                conv_total = max(0, int(iap_total * rng.uniform(0.08, 0.18)))
                ren_total = max(0, int(conv_total * rng.uniform(0.20, 0.40)))
                sub_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": camp_id,
                        "ad_group_id": ag_id,
                        "country_code": ccode,
                        "key_events_in_app_purchase_0": _r6(iap_total * 0.7),
                        "key_events_in_app_purchase_1": _r6(iap_total * 0.3),
                        "key_events_app_store_subscription_convert_3": _r6(conv_total * 0.6),
                        "key_events_app_store_subscription_convert_7": _r6(conv_total * 0.4),
                        "key_events_app_store_subscription_renew_10": _r6(ren_total * 0.5),
                        "key_events_app_store_subscription_renew_20": _r6(ren_total * 0.5),
                    }
                )

        # Natural cohorts (campaign_id = 0, ad_group_id = 0) for Projects 5 & 9
        for pid, prop_id, base_nu in ((5, 291869580, 95), (9, 465939616, 42)):
            for _, ccode, _, cweight in core_countries[:4]:
                nu = max(5, int(base_nu * cweight * rng.uniform(0.8, 1.2)))
                ad_d0 = round(nu * rng.uniform(0.05, 0.12), 6)
                gnu_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": 0,
                        "ad_group_id": 0,
                        "country_code": ccode,
                        "new_users": nu,
                        "first_time_purchasers": max(1, int(nu * 0.02)),
                        "publisher_ad_clicks": int(nu * 0.2),
                        "publisher_ad_impressions": int(nu * 3.5),
                        "total_ad_revenue": _r6(ad_d0 * 1.5),
                        "total_revenue": _r6(ad_d0 * 1.7),
                        "key_events_in_app_purchase": _r6(0.0),
                        "key_events_app_store_subscription_convert": _r6(0.0),
                        "key_events_app_store_subscription_renew": _r6(0.0),
                    }
                )
                ltv_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": 0,
                        "ad_group_id": 0,
                        "country_code": ccode,
                        "new_users": nu,
                        "total_ad_revenue_0": _r6(ad_d0),
                        "taxed_purchase_revenue_0": _r6(ad_d0 * 0.2),
                        "total_revenue_0": _r6(ad_d0 * 1.22),
                    }
                )

    # 2) August window (2026-08-04 ~ 2026-08-26) for Projects 5 & 9 (RLS + target cost tests)
    for d in _date_range(date(2026, 8, 4), date(2026, 8, 26)):
        ds = d.isoformat()
        for pid, cust_id, camp_id, ag_id, day_cost in (
            (5, 4052355625, 23430389989, 50001, 780.0),
            (9, 8524908472, 23406923438, 90001, 36.0),
        ):
            cost_yuan = day_cost * rng.uniform(0.88, 1.12)
            imp = max(200, int(cost_yuan * 120))
            clk = max(5, int(imp * 0.025))
            gad_daily.append(
                {
                    "project_id": pid,
                    "stat_date": ds,
                    "customer_id": cust_id,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "country_criterion_id": 2360,
                    "ad_network_type": "2",
                    "country_code": "ID",
                    "impressions": imp,
                    "clicks": clk,
                    "cost_micros": int(round(cost_yuan * 1_000_000)),
                    "conversions": _r6(clk * 0.3),
                    "conversions_value": _r6(cost_yuan * 0.15),
                    "all_conversions_value": _r6(cost_yuan * 0.25),
                    "ctr": _r6(clk / imp),
                    "cpc_micros": int(round(cost_yuan * 1_000_000 / clk)),
                    "cpm_micros": int(round(cost_yuan * 1_000_000 * 1000 / imp)),
                    "video_views": int(imp * 0.1),
                    "view_through_conversions": _r6(0.0),
                }
            )

    # 3) Continuous 3 full calendar months (2026-09-01 ~ 2026-11-30) for Projects 5 & 9
    # Preserves 3x ad_network_type bridge fanout + clean monthly ROI progression vs target_roi!
    monthly_countries = [c for c in COUNTRIES if c[1] in ("ID", "IN", "BR", "MX", "US")]
    month_roi_lift = {9: 0.90, 10: 1.04, 11: 1.15}
    for d in _date_range(date(2026, 9, 1), date(2026, 11, 30)):
        ds = d.isoformat()
        roi_lift = month_roi_lift[d.month]
        for pid, prop_id, cust_id, camp_id, ag_id, pscale in paid_units:
            for cid, ccode, _, cweight in monthly_countries:
                bridge_cost_yuan = 0.0
                for net_str, nshare in (("2", 0.45), ("8", 0.40), ("4", 0.15)):
                    cost_yuan = 16.0 * pscale * cweight * nshare * rng.uniform(0.88, 1.14)
                    bridge_cost_yuan += cost_yuan
                    imp = max(80, int(cost_yuan * rng.uniform(95, 150)))
                    clk = max(3, int(imp * rng.uniform(0.022, 0.040)))
                    conv = round(clk * rng.uniform(0.24, 0.38), 6)
                    acv0 = round(cost_yuan * 0.10 * roi_lift * rng.uniform(0.90, 1.12), 6)
                    acv6 = round(acv0 + cost_yuan * 0.23 * roi_lift * rng.uniform(0.90, 1.12), 6)
                    gad_daily.append(
                        {
                            "project_id": pid,
                            "stat_date": ds,
                            "customer_id": cust_id,
                            "campaign_id": camp_id,
                            "ad_group_id": ag_id,
                            "country_criterion_id": cid,
                            "ad_network_type": net_str,
                            "country_code": ccode,
                            "impressions": imp,
                            "clicks": clk,
                            "cost_micros": int(round(cost_yuan * 1_000_000)),
                            "conversions": _r6(conv),
                            "conversions_value": _r6(acv0),
                            "all_conversions_value": _r6(acv6),
                            "ctr": _r6(clk / imp),
                            "cpc_micros": int(round(cost_yuan * 1_000_000 / clk)),
                            "cpm_micros": int(round(cost_yuan * 1_000_000 * 1000 / imp)),
                            "video_views": int(imp * 0.18),
                            "view_through_conversions": _r6(conv * 0.05),
                        }
                    )
                    gad_d7.append(
                        {
                            "project_id": pid,
                            "stat_date": ds,
                            "customer_id": cust_id,
                            "campaign_id": camp_id,
                            "ad_group_id": ag_id,
                            "country_criterion_id": cid,
                            "ad_network_type": net_str,
                            "country_code": ccode,
                            "conversions_value_0": _r6(acv0 * 0.9),
                            "all_conversions_value_0": _r6(acv0),
                            "conversions_value_6": _r6(acv6 * 0.9),
                            "all_conversions_value_6": _r6(acv6),
                        }
                    )

                new_u = max(3, int(bridge_cost_yuan * rng.uniform(0.75, 1.35)))
                payers = max(1, int(new_u * rng.uniform(0.03, 0.07)))
                ad_imp = int(new_u * rng.uniform(3.4, 6.2))
                ad_clk = max(1, int(ad_imp * rng.uniform(0.04, 0.08)))
                # Calibrated D0..D6 incremental revenue -> realistic ~0.27..0.37 ROI across months
                d0_ad = round(bridge_cost_yuan * 0.125 * roi_lift * rng.uniform(0.92, 1.08), 6)
                d0_iap = round(bridge_cost_yuan * 0.055 * roi_lift * rng.uniform(0.92, 1.08), 6)
                gnu_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": camp_id,
                        "ad_group_id": ag_id,
                        "country_code": ccode,
                        "new_users": new_u,
                        "first_time_purchasers": payers,
                        "publisher_ad_clicks": ad_clk,
                        "publisher_ad_impressions": ad_imp,
                        "total_ad_revenue": _r6(d0_ad * 1.6),
                        "total_revenue": _r6((d0_ad + d0_iap) * 1.7),
                        "key_events_in_app_purchase": _r6(payers * 1.1),
                        "key_events_app_store_subscription_convert": _r6(payers * 0.24),
                        "key_events_app_store_subscription_renew": _r6(payers * 0.09),
                    }
                )
                ltv_row_m: dict[str, Any] = {
                    "project_id": pid,
                    "property_id": prop_id,
                    "first_session_date": ds,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "country_code": ccode,
                    "new_users": new_u,
                }
                for day_i in range(7):
                    decay = 1.0 if day_i == 0 else 0.24 / day_i
                    ad_i = round(d0_ad * decay, 6)
                    iap_i = round(d0_iap * decay, 6)
                    ltv_row_m[f"total_ad_revenue_{day_i}"] = _r6(ad_i)
                    ltv_row_m[f"taxed_purchase_revenue_{day_i}"] = _r6(iap_i)
                    ltv_row_m[f"total_revenue_{day_i}"] = _r6(ad_i + iap_i * 1.15)
                ltv_rows.append(ltv_row_m)

                left_row_m: dict[str, Any] = {
                    "project_id": pid,
                    "property_id": prop_id,
                    "first_session_date": ds,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "country_code": ccode,
                    "new_users": new_u,
                }
                for day_k in range(1, 14):
                    left_row_m[f"active_users_{day_k}"] = max(
                        0, int(new_u * (0.31 / (day_k**0.65)))
                    )
                left_rows.append(left_row_m)

                iap_total = round(max(1.0, payers * rng.uniform(1.05, 1.25)), 6)
                conv_total = round(max(0.20, payers * rng.uniform(0.22, 0.34)), 6)
                ren_total = round(max(0.08, conv_total * rng.uniform(0.28, 0.46)), 6)
                sub_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "first_session_date": ds,
                        "campaign_id": camp_id,
                        "ad_group_id": ag_id,
                        "country_code": ccode,
                        "key_events_in_app_purchase_0": _r6(iap_total * 0.7),
                        "key_events_in_app_purchase_1": _r6(iap_total * 0.3),
                        "key_events_app_store_subscription_convert_3": _r6(conv_total * 0.6),
                        "key_events_app_store_subscription_convert_7": _r6(conv_total * 0.4),
                        "key_events_app_store_subscription_renew_10": _r6(ren_total * 0.5),
                        "key_events_app_store_subscription_renew_20": _r6(ren_total * 0.5),
                    }
                )

    # 4) Slot daily derived deterministically from country_daily so for EVERY
    # (project_id, stat_date, ad_group_id, ad_network_type), SUM(slot_daily) == SUM(country_daily)
    # down to the exact single micro-unit!
    slot_agg: dict[tuple[int, str, int, int, int, str], dict[str, Any]] = {}
    for row in gad_daily:
        skey = (
            int(row["project_id"]),
            str(row["stat_date"]),
            int(row["customer_id"]),
            int(row["campaign_id"]),
            int(row["ad_group_id"]),
            str(row["ad_network_type"]),
        )
        bucket = slot_agg.setdefault(
            skey,
            {
                "cost_micros": 0,
                "impressions": 0,
                "clicks": 0,
                "conversions": Decimal("0.000000"),
                "conversions_value": Decimal("0.000000"),
                "view_through_conversions": Decimal("0.000000"),
            },
        )
        bucket["cost_micros"] += int(row["cost_micros"])
        bucket["impressions"] += int(row["impressions"])
        bucket["clicks"] += int(row["clicks"])
        bucket["conversions"] += Decimal(str(row["conversions"]))
        bucket["conversions_value"] += Decimal(str(row["conversions_value"]))
        bucket["view_through_conversions"] += Decimal(str(row["view_through_conversions"]))

    slot_rows: list[dict[str, Any]] = []
    for (pid, ds, cust_id, camp_id, ag_id, net_s), totals in sorted(slot_agg.items()):
        if net_s == "2":
            slot_splits: tuple[tuple[str, float], ...] = (("3", 0.72), ("4", 0.28))
        else:
            # YouTube ("8") and Content ("4") map to slot "5" (CONTENT/GDN)
            slot_splits = (("5", 1.0),)
        s_weights = [w for _, w in slot_splits]
        s_costs = _split_exact_int(totals["cost_micros"], s_weights)
        s_imps = _split_exact_int(totals["impressions"], s_weights)
        s_clks = _split_exact_int(totals["clicks"], s_weights)
        s_convs = _split_exact_decimal6(totals["conversions"], s_weights)
        s_cvals = _split_exact_decimal6(totals["conversions_value"], s_weights)
        s_vtcs = _split_exact_decimal6(totals["view_through_conversions"], s_weights)
        for idx, (slot_s, _) in enumerate(slot_splits):
            imp = s_imps[idx]
            clk = s_clks[idx]
            cost_m = s_costs[idx]
            slot_rows.append(
                {
                    "project_id": pid,
                    "stat_date": ds,
                    "customer_id": cust_id,
                    "campaign_id": camp_id,
                    "ad_group_id": ag_id,
                    "ad_network_type": net_s,
                    "slot": slot_s,
                    "impressions": imp,
                    "clicks": clk,
                    "cost_micros": cost_m,
                    "conversions": s_convs[idx],
                    "conversions_value": s_cvals[idx],
                    "ctr": _r6(clk / imp) if imp > 0 else _r6(0.0),
                    "cpc_micros": int(round(cost_m / clk)) if clk > 0 else 0,
                    "cpm_micros": int(round(cost_m * 1000 / imp)) if imp > 0 else 0,
                    "view_through_conversions": s_vtcs[idx],
                }
            )

    # 5) Version / Device Branding / Model (Projects 5 & 9 across Aug + Sept-Nov, 0-based day_n)
    ver_rows: list[dict[str, Any]] = []
    brand_rows: list[dict[str, Any]] = []
    model_rows: list[dict[str, Any]] = []
    vd_dates = [
        date(2026, 7, 29),
        date(2026, 8, 1),
        date(2026, 8, 5),
        date(2026, 8, 10),
        date(2026, 8, 12),
        date(2026, 9, 15),
        date(2026, 10, 15),
        date(2026, 11, 15),
    ]
    vd_project_specs = (
        (
            9,
            465939616,
            23406923438,
            90001,
            (
                ("2.5.3", 23406923438, 180),
                ("2.5.2", 0, 18),
                ("2.4", 0, 8),
                ("2.3.2", 0, 5),
                ("2.5.1", 0, 4),
                ("2.1.3", 0, 3),
            ),
        ),
        (
            5,
            291869580,
            23430389989,
            50001,
            (
                ("2.14.1", 23430389989, 260),
                ("2.14", 23430389989, 110),
                ("2.13", 0, 24),
            ),
        ),
    )
    for pid, prop_id, main_camp_id, main_ag_id, app_versions in vd_project_specs:
        for fsd in vd_dates:
            for ver, camp_id, base_u in app_versions:
                d0_u = max(1, int(base_u * rng.uniform(0.85, 1.15)))
                d1_u = max(0, int(d0_u * rng.uniform(0.03, 0.09)))
                for day_n, au, imp_mult, ftp in (
                    (0, d0_u, 1.8, max(1 if d0_u >= 5 else 0, int(round(d0_u * 0.035)))),
                    (1, d1_u, 1.2, max(0, int(round(d1_u * 0.025)))),
                ):
                    imp = int(au * imp_mult)
                    ver_rows.append(
                        {
                            "project_id": pid,
                            "property_id": prop_id,
                            "stat_date": (fsd + timedelta(days=day_n)).isoformat(),
                            "first_session_date": fsd.isoformat(),
                            "campaign_id": camp_id,
                            "ad_group_id": main_ag_id if camp_id else 0,
                            "app_version": ver,
                            "active_users": au,
                            "publisher_ad_impressions": imp,
                            "total_ad_revenue": _r6(imp * rng.uniform(0.030, 0.045)),
                            "first_time_purchasers": ftp,
                            "day_n": day_n,
                        }
                    )

            for brand, bweight in DEVICE_BRANDS:
                d0_u = max(2, int(220 * bweight * rng.uniform(0.85, 1.15)))
                d1_u = max(0, int(d0_u * rng.uniform(0.02, 0.08)))
                for day_n, au, ftp in ((0, d0_u, 1 if d0_u > 30 else 0), (1, d1_u, 0)):
                    imp = int(au * rng.uniform(1.5, 2.6))
                    brand_rows.append(
                        {
                            "project_id": pid,
                            "property_id": prop_id,
                            "stat_date": (fsd + timedelta(days=day_n)).isoformat(),
                            "first_session_date": fsd.isoformat(),
                            "campaign_id": main_camp_id,
                            "ad_group_id": main_ag_id,
                            "mobile_device_branding": brand,
                            "active_users": au,
                            "publisher_ad_impressions": imp,
                            "total_ad_revenue": _r6(imp * rng.uniform(0.028, 0.046)),
                            "first_time_purchasers": ftp,
                            "day_n": day_n,
                        }
                    )

            for idx, model in enumerate(DEVICE_MODELS):
                d0_u = max(1, int((15 - idx) * rng.uniform(0.8, 1.2)))
                imp = int(d0_u * rng.uniform(1.5, 2.5))
                model_rows.append(
                    {
                        "project_id": pid,
                        "property_id": prop_id,
                        "stat_date": fsd.isoformat(),
                        "first_session_date": fsd.isoformat(),
                        "campaign_id": main_camp_id,
                        "ad_group_id": main_ag_id,
                        "device_model": model,
                        "active_users": d0_u,
                        "publisher_ad_impressions": imp,
                        "total_ad_revenue": _r6(imp * rng.uniform(0.025, 0.042)),
                        "first_time_purchasers": 0,
                        "day_n": 0,
                    }
                )

    # 6) IAA Reports (report_id = 1, 5, 11) — 1-based day_n & INT YYYYMMDD dates
    ga_reports: list[dict[str, Any]] = []
    iaa_summary: list[dict[str, Any]] = []
    iaa_ad_unit: list[dict[str, Any]] = []
    iaa_left: list[dict[str, Any]] = []
    iaa_dur: list[dict[str, Any]] = []

    iaa_configs = (
        (
            1,
            5,
            "291869580",
            "(正式·dev)vv05-WhatsRecovery-",
            date(2026, 7, 15),
            date(2026, 7, 21),
            (("2.14", 980, 1.05), ("2.12", 940, 1.00)),
            (
                ("WhatsRecovery_Inter_UV_Enter", 0.52),
                ("WhatsRecovery_Inter_UV_Other", 0.16),
                ("WhatsRecovery_Adaptive_B_All", 0.20),
                ("WhatsRecovery_Openad_B_Switch", 0.12),
            ),
        ),
        (
            5,
            3,
            "306422963",
            "(测试)vv05-WhatsWeb",
            date(2026, 7, 21),
            date(2026, 7, 27),
            (("3.5.1", 1450, 1.08), ("3.5", 2900, 1.00)),
            (
                ("WhatsScan_Inter_B_Enter", 0.45),
                ("WhatsScan_Inter_B_Back", 0.20),
                ("WhatsScan_Reward_Unlock", 0.18),
                ("WhatsScan_Adaptive_Home", 0.10),
                ("WhatsScan_Openad_Launch", 0.07),
            ),
        ),
        (
            11,
            9,
            "465939616",
            "(正式·local)vv05-VideoDownloader",
            date(2026, 11, 30),
            date(2026, 12, 6),
            (("2.5.4", 230, 1.06), ("2.5.3", 130, 1.00)),
            (
                ("AVideoD_Inter_B_Enter", 0.48),
                ("AVideoD_Inter_B_Download", 0.22),
                ("AVideoD_Reward_HD", 0.15),
                ("AVideoD_Adaptive_Bottom", 0.10),
                ("AVideoD_Openad_Resume", 0.05),
            ),
        ),
    )

    for rep_id, pid, prop_id, pname, sdate, edate, versions, unit_specs in iaa_configs:
        ga_reports.append(
            {
                "id": rep_id,
                "project_id": pid,
                "property_id": prop_id,
                "property_name": pname,
                "start_date": sdate.isoformat(),
                "end_date": edate.isoformat(),
                "session_date_start": sdate.isoformat(),
                "session_date_end": edate.isoformat(),
                "uname": "synthetic",
                "status": 1,
                "progress": 100,
                "success_detail": json.dumps({"summary_overview": {"status": 1}}),
                "add_time": f"{edate.isoformat()} 23:00:00",
            }
        )
        for ver, daily_nu, ver_lift in versions:
            for fsd in _date_range(sdate, edate):
                fsd_int = _date_to_int(fsd)
                # Natural observation cap: last cohort day only observes day_n = 1 (no day_n = 2)!
                max_obs_day = (edate - fsd).days + 1
                for ctry, cshare in (("ID", 0.55), ("US", 0.45)):
                    nu_d1 = max(10, int(daily_nu * cshare * rng.uniform(0.88, 1.12)))
                    for day_n in range(1, min(7, max_obs_day) + 1):
                        stat_int = _date_to_int(fsd + timedelta(days=day_n - 1))
                        if day_n == 1:
                            au = nu_d1
                            nu_col = nu_d1
                        else:
                            ret_rate = (
                                (0.34 if rep_id == 5 else 0.11) * ver_lift / ((day_n - 1) ** 0.55)
                            )
                            au = max(1, int(nu_d1 * ret_rate * rng.uniform(0.9, 1.1)))
                            nu_col = 0
                        imp = int(au * rng.uniform(5.0, 9.5))
                        ad_rev = round(imp * rng.uniform(0.008, 0.022) * ver_lift, 4)
                        tot_rev = round(ad_rev * 1.12, 4)
                        dur_sec = round(
                            au * rng.uniform(110.0, 420.0) * (1.2 if day_n >= 2 else 1.0), 2
                        )
                        add_ts = f"{edate.isoformat()} 23:00:00"
                        iaa_summary.append(
                            {
                                "property_id": prop_id,
                                "report_id": rep_id,
                                "app_version": ver,
                                "first_session_date": fsd_int,
                                "date": stat_int,
                                "country": ctry,
                                "new_users": nu_col,
                                "active_users": au,
                                "total_ad_revenue": ad_rev,
                                "total_revenue": tot_rev,
                                "publisher_ad_impressions": imp,
                                "user_engagement_duration": dur_sec,
                                "day_n": day_n,
                                "add_time": add_ts,
                            }
                        )
                        iaa_left.append(
                            {
                                "property_id": prop_id,
                                "report_id": rep_id,
                                "app_version": ver,
                                "first_session_date": fsd_int,
                                "date": stat_int,
                                "country": ctry,
                                "new_users": nu_col,
                                "active_users": au,
                                "day_n": day_n,
                                "add_time": add_ts,
                            }
                        )
                        iaa_dur.append(
                            {
                                "property_id": prop_id,
                                "report_id": rep_id,
                                "app_version": ver,
                                "first_session_date": fsd_int,
                                "date": stat_int,
                                "country": ctry,
                                "new_users": nu_col,
                                "active_users": au,
                                "user_engagement_duration": dur_sec,
                                "day_n": day_n,
                                "add_time": add_ts,
                            }
                        )
                        if day_n == 1:
                            for uname, ushare in unit_specs:
                                u_imp = max(1, int(imp * ushare))
                                u_rev = round(ad_rev * ushare, 4)
                                iaa_ad_unit.append(
                                    {
                                        "property_id": prop_id,
                                        "report_id": rep_id,
                                        "app_version": ver,
                                        "ad_unit_name": uname,
                                        "first_session_date": fsd_int,
                                        "date": stat_int,
                                        "country": ctry,
                                        "new_users": nu_d1,
                                        "active_users": max(
                                            1, int(nu_d1 * min(0.95, ushare * 1.4))
                                        ),
                                        "publisher_ad_impressions": u_imp,
                                        "publisher_ad_clicks": max(
                                            1, int(u_imp * rng.uniform(0.08, 0.35))
                                        ),
                                        "total_ad_revenue": u_rev,
                                        "day_n": 1,
                                        "add_time": add_ts,
                                    }
                                )

    # 7) Firebase ga4_ad_event_daily (project_id=5) + admob_report_unit (report_id=14)
    ga4_events: list[dict[str, Any]] = []
    admob_units: list[dict[str, Any]] = []
    admob_meta = {last5: admob_name for _, _, last5, admob_name, _ in FIREBASE_PLACEMENTS}
    for d in _date_range(date(2026, 8, 20), date(2026, 8, 23)):
        d_int = _date_to_int(d)
        for ver in ("2.14", "2.14.1"):
            for ad_name, ad_unit, last5, _, pweight in FIREBASE_PLACEMENTS:
                req = max(100, int(10000 * pweight * rng.uniform(0.85, 1.15)))
                imm = int(req * (0.20 if "Adaptive" in ad_name else 0.58))
                loading = int(req * rng.uniform(0.03, 0.12))
                fail_sw = int(req * rng.uniform(0.02, 0.08))
                fail_ld = int(req * rng.uniform(0.02, 0.06))
                fail_net = int(req * rng.uniform(0.01, 0.03))
                clicks = max(5, int((imm + loading) * rng.uniform(0.08, 0.34)))
                reward_done = int(req * 0.05) if "Inter" in ad_name else 0
                ga4_events.append(
                    {
                        "project_id": 5,
                        "date": d_int,
                        "ad_name": ad_name,
                        "ad_unit": ad_unit,
                        "ad_unit_last5": last5,
                        "app_version": ver,
                        "req_show": req,
                        "click": clicks,
                        "showed_immediately": imm,
                        "showed_loading": loading,
                        "show_fail_page_switch": fail_sw,
                        "show_fail_x": int(req * 0.01),
                        "show_fail_no_network": fail_net,
                        "show_fail_other": int(req * 0.01),
                        "show_fail_loading": fail_ld,
                        "reward_watch_done": reward_done,
                        "json": json.dumps({"source": "synthetic"}),
                        "add_time": f"{d.isoformat()} 23:30:00",
                    }
                )
            for last5, admob_name in sorted(admob_meta.items()):
                earn_yuan = rng.uniform(35.0, 140.0)
                imp = int(earn_yuan * rng.uniform(45, 90))
                admob_units.append(
                    {
                        "report_id": 14,
                        "publisher_id": "pub-0000000000000000",
                        "admob_appid": "ca-app-pub-synthetic",
                        "date": d_int,
                        "app_name": "Recover deleted Messages",
                        "app_version": ver,
                        "ad_unit": f"ca-app-pub-synthetic/{last5}",
                        "ad_unit_last5": last5,
                        "ad_unit_name": admob_name,
                        "ad_request": int(imp * 1.3),
                        "clicks": max(10, int(imp * 0.12)),
                        "estimated_earnings": int(round(earn_yuan * 1_000_000)),
                        "impressions": imp,
                        "matched_requests": int(imp * 1.1),
                        "add_time": f"{d.isoformat()} 23:35:00",
                    }
                )

    return {
        "projects": projects,
        "country_info": country_rows,
        "config_ad_dimension_enum": dim_enums,
        "config_project_target_roi": target_rois,
        "asset_tag_dict": asset_tags,
        "google_ads_customer_account": customer_accounts,
        "google_ads_customer_account_mapping": account_mappings,
        "google_ads_campaign": campaigns,
        "google_ads_ad_group": ad_groups,
        "google_ads_ad_group_country_daily": gad_daily,
        "google_ads_ad_group_country_d7": gad_d7,
        "google_ads_ad_group_slot_daily": slot_rows,
        "ga4_ad_group_new_user": gnu_rows,
        "ga4_ad_group_new_user_taxed_ltv": ltv_rows,
        "ga4_ad_group_new_user_left": left_rows,
        "ga4_ad_group_new_user_subscription_ltv": sub_rows,
        "ga4_ad_group_version_daily": ver_rows,
        "ga4_ad_group_device_branding_daily": brand_rows,
        "ga4_ad_group_device_model_daily": model_rows,
        "ga_report": ga_reports,
        "ga_report_summary_overview": iaa_summary,
        "ga_report_ad_unit": iaa_ad_unit,
        "ga_report_user_left": iaa_left,
        "ga_report_active_duration": iaa_dur,
        "ga4_ad_event_daily": ga4_events,
        "admob_report_unit": admob_units,
    }


def build_seed_bundle(seed: int = DEFAULT_SEED) -> SeedBundle:
    """Build deterministic synthetic rows for all MySQL and Doris test tables."""
    rng = random.Random(seed)
    return SeedBundle(mysql=_build_mysql_tables(rng), doris=_build_doris_tables(rng))


def _sql_literal(value: Any, *, engine: str) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if isinstance(value, list):
        if engine == "doris":
            inner = ", ".join(_sql_literal(item, engine=engine) for item in value)
            return f"[{inner}]"
        escaped = json.dumps(value, ensure_ascii=False).replace("\\", "\\\\").replace("'", "''")
        return f"'{escaped}'"
    escaped = str(value).replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}'"


def _render_insert_batches(
    table: str, rows: list[dict[str, Any]], *, engine: str, batch_size: int = BATCH_SIZE
) -> list[str]:
    if not rows:
        return []
    # Group rows with identical column sets (e.g. taxed_ltv paid vs natural cohorts)
    by_cols: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for row in rows:
        cols = tuple(row.keys())
        by_cols.setdefault(cols, []).append(row)

    statements: list[str] = []
    for cols, group_rows in by_cols.items():
        col_list = ", ".join(f"`{col}`" for col in cols)
        for idx in range(0, len(group_rows), batch_size):
            chunk = group_rows[idx : idx + batch_size]
            values_sql = ", ".join(
                "(" + ", ".join(_sql_literal(r[c], engine=engine) for c in cols) + ")"
                for r in chunk
            )
            statements.append(f"INSERT INTO `{table}` ({col_list}) VALUES {values_sql};")
    return statements


def _split_sql_statements(sql_text: str) -> list[str]:
    cleaned_lines = [line for line in sql_text.splitlines() if not line.lstrip().startswith("--")]
    raw_stmts = "\n".join(cleaned_lines).split(";")
    return [stmt.strip() for stmt in raw_stmts if stmt.strip()]


def _load_dotenv_defaults(env_file: Path) -> None:
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _wait_for_doris_be(conn: Any, timeout_sec: int = 90) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        with conn.cursor() as cur:
            cur.execute("SHOW BACKENDS")
            rows = cur.fetchall()
            cols = [desc[0].lower() for desc in cur.description]
            if "alive" in cols:
                alive_idx = cols.index("alive")
                if any(str(row[alive_idx]).lower() == "true" for row in rows):
                    return
        time.sleep(3)
    raise TimeoutError("Timed out waiting for Doris BE to become Alive=true")


def _seed_engine(
    *,
    engine: str,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str,
    schema_path: Path,
    table_rows: dict[str, list[dict[str, Any]]],
    init_schema: bool,
    truncate: bool,
) -> None:
    import pymysql

    conn = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        connect_timeout=10,
        read_timeout=60,
        charset="utf8mb4",
        autocommit=True,
    )
    try:
        if engine == "doris":
            _wait_for_doris_be(conn)
        with conn.cursor() as cur:
            if init_schema:
                for stmt in _split_sql_statements(schema_path.read_text(encoding="utf-8")):
                    cur.execute(stmt)
            cur.execute(f"USE `{database}`")
            for table, rows in table_rows.items():
                if truncate:
                    cur.execute(f"TRUNCATE TABLE `{table}`")
                for stmt in _render_insert_batches(table, rows, engine=engine):
                    cur.execute(stmt)
                print(f"[{engine.upper()}] seeded {table}: {len(rows)} rows")
    finally:
        conn.close()


def _dump_sql_files(out_dir: Path, bundle: SeedBundle) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for engine, tables in (("mysql", bundle.mysql), ("doris", bundle.doris)):
        lines = ["USE `tianji_bi`;\n"]
        for table, rows in tables.items():
            lines.append(f"-- {table} ({len(rows)} rows)")
            lines.append(f"TRUNCATE TABLE `{table}`;")
            lines.extend(_render_insert_batches(table, rows, engine=engine))
            lines.append("")
        out_path = out_dir / f"seed_{engine}.sql"
        out_path.write_text("\n".join(lines), encoding="utf-8")
        print(f"Exported {out_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed DataPilot test MySQL and Doris databases.")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="Random seed")
    parser.add_argument("--mysql-only", action="store_true", help="Only seed MySQL")
    parser.add_argument("--doris-only", action="store_true", help="Only seed Doris")
    parser.add_argument("--skip-schema", action="store_true", help="Skip running schema DDL")
    parser.add_argument("--truncate", action="store_true", help="Truncate tables before inserting")
    parser.add_argument("--dump-sql", type=Path, help="Export SQL seed files instead of DB write")
    args = parser.parse_args()

    _load_dotenv_defaults(BASE_DIR / ".env")
    bundle = build_seed_bundle(seed=args.seed)

    if args.dump_sql:
        _dump_sql_files(args.dump_sql, bundle)
        return

    if not args.doris_only:
        _seed_engine(
            engine="mysql",
            host=os.environ.get("TEST_MYSQL_HOST", "127.0.0.1"),
            port=int(os.environ.get("TEST_MYSQL_PORT", "13306")),
            user=os.environ.get("TEST_MYSQL_USER", "root"),
            password=os.environ.get("TEST_MYSQL_PASSWORD", "datapilot_test"),
            database=os.environ.get("TEST_MYSQL_DB", "tianji_bi"),
            schema_path=MYSQL_SCHEMA_PATH,
            table_rows=bundle.mysql,
            init_schema=not args.skip_schema,
            truncate=args.truncate,
        )

    if not args.mysql_only:
        _seed_engine(
            engine="doris",
            host=os.environ.get("TEST_DORIS_HOST", "127.0.0.1"),
            port=int(os.environ.get("TEST_DORIS_PORT", "19030")),
            user=os.environ.get("TEST_DORIS_USER", "root"),
            password=os.environ.get("TEST_DORIS_PASSWORD", ""),
            database=os.environ.get("TEST_DORIS_DB", "tianji_bi"),
            schema_path=DORIS_SCHEMA_PATH,
            table_rows=bundle.doris,
            init_schema=not args.skip_schema,
            truncate=args.truncate,
        )


if __name__ == "__main__":
    main()
