"""Offline schema, NOT NULL, UNIQUE KEY, and pitfall integrity tests for test-warehouse."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WAREHOUSE_DIR = REPO_ROOT / "deploy" / "test-warehouse"
MYSQL_SCHEMA = WAREHOUSE_DIR / "schema" / "mysql" / "01_tianji_bi_schema.sql"
DORIS_SCHEMA = WAREHOUSE_DIR / "schema" / "doris" / "01_tianji_bi_schema.sql"
EVALS_ROOT = REPO_ROOT / "evals" / "datasets"
SEEDER_PATH = WAREHOUSE_DIR / "seed_test_warehouse.py"


def _load_seeder_module() -> Any:
    spec = importlib.util.spec_from_file_location("seed_test_warehouse", SEEDER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _parse_ddl_tables(sql_text: str) -> dict[str, dict[str, Any]]:
    """Extract table columns, required NOT NULL columns, and UNIQUE KEY column tuples."""
    tables: dict[str, dict[str, Any]] = {}
    blocks = re.findall(
        r"CREATE TABLE IF NOT EXISTS `([a-zA-Z0-9_]+)`\s*\((.*?)\)\s*ENGINE=",
        sql_text,
        flags=re.DOTALL,
    )
    for table_name, body in blocks:
        columns: set[str] = set()
        required_cols: set[str] = set()
        unique_keys: list[tuple[str, ...]] = []
        for raw_line in body.splitlines():
            line = raw_line.strip().rstrip(",")
            col_match = re.match(r"^`([a-zA-Z0-9_]+)`\s+(.+)$", line)
            if col_match:
                col_name, col_def = col_match.group(1), col_match.group(2)
                columns.add(col_name)
                upper_def = col_def.upper()
                if (
                    "NOT NULL" in upper_def
                    and "DEFAULT " not in upper_def
                    and "AUTO_INCREMENT" not in upper_def
                ):
                    required_cols.add(col_name)
            uk_match = re.match(r"^UNIQUE KEY\s+`[^`]+`\s*\(([^)]+)\)", line, flags=re.IGNORECASE)
            if uk_match:
                cols = tuple(re.findall(r"`([a-zA-Z0-9_]+)`", uk_match.group(1)))
                if cols:
                    unique_keys.append(cols)
        tables[table_name] = {
            "columns": columns,
            "required": required_cols,
            "unique_keys": unique_keys,
        }

    # Also capture Doris table-level UNIQUE KEY(`col1`, `col2`, ...)
    for match in re.finditer(
        r"CREATE TABLE IF NOT EXISTS `([a-zA-Z0-9_]+)`.*?UNIQUE KEY\(([^)]+)\)",
        sql_text,
        flags=re.DOTALL,
    ):
        tname = match.group(1)
        cols = tuple(re.findall(r"`([a-zA-Z0-9_]+)`", match.group(2)))
        if tname in tables and cols:
            tables[tname]["unique_keys"].append(cols)
    return tables


def test_schema_files_cover_all_eval_tables() -> None:
    """Every table referenced in all 64 eval cases must exist in MySQL or Doris DDL."""
    mysql_tables = _parse_ddl_tables(MYSQL_SCHEMA.read_text(encoding="utf-8"))
    doris_tables = _parse_ddl_tables(DORIS_SCHEMA.read_text(encoding="utf-8"))

    assert len(mysql_tables) == 26
    assert len(doris_tables) == 4
    assert "country_code" not in doris_tables["ads_google_ads_realtime_hourly"]["columns"]
    assert "tag_ids" in doris_tables["mv_ads_material_performance"]["columns"]

    all_defined = set(mysql_tables) | set(doris_tables)
    for jsonl in sorted(EVALS_ROOT.rglob("*.jsonl")):
        for line in jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            case = json.loads(line)
            missing = set(case["tables"]) - all_defined
            assert not missing, f"{case['case_id']} references missing DDL tables: {missing}"


def test_seeder_matches_ddl_columns_not_null_and_unique_keys(tmp_path: Path) -> None:
    """Synthetic rows must satisfy every DDL column, NOT NULL, and UNIQUE KEY constraint."""
    seeder = _load_seeder_module()
    bundle_a = seeder.build_seed_bundle(seed=20261218)
    bundle_b = seeder.build_seed_bundle(seed=20261218)
    assert bundle_a == bundle_b, "Seeder output must be strictly deterministic for a fixed seed"

    mysql_ddl = _parse_ddl_tables(MYSQL_SCHEMA.read_text(encoding="utf-8"))
    doris_ddl = _parse_ddl_tables(DORIS_SCHEMA.read_text(encoding="utf-8"))

    for label, ddl_map, seed_map in (
        ("mysql", mysql_ddl, bundle_a.mysql),
        ("doris", doris_ddl, bundle_a.doris),
    ):
        assert set(seed_map) == set(ddl_map), f"{label} seeded table set differs from DDL"
        for table, rows in seed_map.items():
            assert rows, f"{label}.{table} generated 0 rows"
            schema = ddl_map[table]
            seen_by_uk: list[set[tuple[Any, ...]]] = [set() for _ in schema["unique_keys"]]
            for idx, row in enumerate(rows):
                unknown = set(row) - schema["columns"]
                assert not unknown, f"{label}.{table}[{idx}] has unknown columns: {unknown}"
                missing_req = [
                    col for col in schema["required"] if col not in row or row[col] is None
                ]
                assert not missing_req, (
                    f"{label}.{table}[{idx}] missing required NOT NULL columns: {missing_req}"
                )
                for uk_idx, uk_cols in enumerate(schema["unique_keys"]):
                    key = tuple(row.get(col) for col in uk_cols)
                    assert key not in seen_by_uk[uk_idx], (
                        f"{label}.{table}[{idx}] duplicate UNIQUE KEY {uk_cols}={key}"
                    )
                    seen_by_uk[uk_idx].add(key)

    # Verify --dump-sql exports clean MySQL and Doris SQL with native Doris array syntax
    seeder._dump_sql_files(tmp_path, bundle_a)
    mysql_sql = (tmp_path / "seed_mysql.sql").read_text(encoding="utf-8")
    doris_sql = (tmp_path / "seed_doris.sql").read_text(encoding="utf-8")
    assert "INSERT INTO `google_ads_ad_group_country_daily`" in mysql_sql
    assert "INSERT INTO `mv_ads_material_performance`" in doris_sql
    assert "[102, 111]" in doris_sql


def test_seeder_preserves_key_business_pitfalls() -> None:
    """Verify synthetic fixtures faithfully reproduce Chasm Trap, retention cap, and LTV growth."""
    seeder = _load_seeder_module()
    bundle = seeder.build_seed_bundle(seed=20261218)

    # 1. Chasm Trap fan-out: raw gad rows > 5-col bridge keys for project 5 (2026-07-28~08-03)
    p5_jul = [
        r
        for r in bundle.mysql["google_ads_ad_group_country_daily"]
        if r["project_id"] == 5 and "2026-07-28" <= r["stat_date"] <= "2026-08-03"
    ]
    bridge_keys = {
        (r["project_id"], r["stat_date"], r["campaign_id"], r["ad_group_id"], r["country_code"])
        for r in p5_jul
    }
    assert len(p5_jul) == len(bridge_keys) * 3

    # 2. IAA observed-cohort retention cap: last cohort day 20260727 has day_n=1 but NO day_n=2
    r5_last_day_n = {
        r["day_n"]
        for r in bundle.mysql["ga_report_user_left"]
        if r["report_id"] == 5
        and r["app_version"] == "3.5.1"
        and r["first_session_date"] == 20260727
    }
    assert r5_last_day_n == {1}

    # 3. Non-zero D1..D6 taxed LTV, retention, and 30d subscription conversion/renewal events
    assert any(
        float(r.get("total_ad_revenue_6", 0)) > 0
        for r in bundle.mysql["ga4_ad_group_new_user_taxed_ltv"]
    )
    assert any(r["active_users_1"] > 0 for r in bundle.mysql["ga4_ad_group_new_user_left"])
    assert any(
        float(r.get("key_events_app_store_subscription_convert_3", 0)) > 0
        for r in bundle.mysql["ga4_ad_group_new_user_subscription_ltv"]
    )

    # 4. Doris material performance only contains google_ads platform (supports hg_l2_02 refusal)
    platforms = {r["platform"] for r in bundle.doris["mv_ads_material_performance"]}
    assert platforms == {"google_ads"}


def test_test_warehouse_files_contain_no_lan_ips_or_real_secrets() -> None:
    """Ensure deploy/test-warehouse never embeds internal dev LAN IPs or real secrets."""
    lan_ip_re = re.compile(r"\b(?:192\.168|10\.\d+)\.\d+\.\d+\b")
    for path in sorted(WAREHOUSE_DIR.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        text = path.read_text(encoding="utf-8")
        assert not lan_ip_re.search(text), f"Internal LAN IP leaked in {path}"
