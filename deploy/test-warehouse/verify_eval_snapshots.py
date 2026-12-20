"""Read-only verifier and snapshot refresher for evals/datasets against test Docker DBs.

Executes every L1 gold SQL, cross-source query pair, L2 safe_gold_sql, and L3
required_evidence_queries against the configured MySQL + Doris test warehouse.

Usage:
    # Verify all modular eval SQL queries & stored snapshots (60 cases) without modifying files
    uv run --with pymysql python deploy/test-warehouse/verify_eval_snapshots.py

    # Verify and atomically refresh verified_snapshot fields inside evals/datasets/**
    uv run --with pymysql python deploy/test-warehouse/verify_eval_snapshots.py --refresh-snapshots
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
EVALS_ROOT = BASE_DIR.parents[1] / "evals" / "datasets"


def _load_dotenv_defaults(env_file: Path) -> None:
    if not env_file.exists():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def _json_safe(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (int, float, str, bool)) or val is None:
        return val
    return str(val)


def _run_sql(conns: dict[str, Any], engine: str, sql: str) -> list[dict[str, Any]]:
    with conns[engine].cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    return [{k: _json_safe(v) for k, v in row.items()} for row in rows]


def _build_snapshot(
    rows: list[dict[str, Any]], *, verified_at: str, max_sample: int = 5
) -> dict[str, Any]:
    cols = list(rows[0].keys()) if rows else []
    return {
        "verified_at": verified_at,
        "row_count": len(rows),
        "columns": cols,
        "sample_rows": rows[:max_sample],
    }


def _cell_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) or isinstance(expected, bool):
        return actual is expected
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        return math.isclose(float(actual), float(expected), rel_tol=1e-6, abs_tol=1e-6)
    return actual == expected


def _snapshot_matches(actual: dict[str, Any], stored: dict[str, Any] | None) -> str | None:
    if not stored:
        return "stored verified_snapshot is missing"
    if actual["row_count"] != stored.get("row_count"):
        return f"row_count drift: live={actual['row_count']} vs stored={stored.get('row_count')}"
    if actual["columns"] != stored.get("columns"):
        return f"columns drift: live={actual['columns']} vs stored={stored.get('columns')}"
    stored_rows = stored.get("sample_rows") or []
    if len(actual["sample_rows"]) != len(stored_rows):
        return (
            f"sample_rows len drift: live={len(actual['sample_rows'])} vs stored={len(stored_rows)}"
        )
    for idx, (act_row, exp_row) in enumerate(zip(actual["sample_rows"], stored_rows, strict=True)):
        if list(act_row.keys()) != list(exp_row.keys()):
            return f"sample_rows[{idx}] keys drift"
        for key in act_row:
            if not _cell_equal(act_row[key], exp_row.get(key)):
                return (
                    f"sample_rows[{idx}].{key} drift: "
                    f"live={act_row[key]!r} vs stored={exp_row.get(key)!r}"
                )
    return None


def _join_cross_source(
    duckdb_sql: str, results: dict[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    import duckdb
    import pyarrow as pa

    with duckdb.connect(":memory:") as dconn:
        for alias, rows in results.items():
            table = pa.Table.from_pylist(rows)
            dconn.register(alias, table)
        rel = dconn.execute(duckdb_sql)
        cols = [desc[0] for desc in rel.description]
        raw_rows = rel.fetchall()
    return [{col: _json_safe(val) for col, val in zip(cols, row, strict=True)} for row in raw_rows]


def main() -> None:
    import pymysql

    parser = argparse.ArgumentParser(description="Verify eval SQLs against Docker test databases.")
    parser.add_argument(
        "--refresh-snapshots",
        action="store_true",
        help="Write refreshed verified_snapshot back into evals/datasets/**.jsonl",
    )
    parser.add_argument(
        "--verified-at",
        default=dt.date.today().isoformat(),
        help="YYYY-MM-DD date tag written into verified_snapshot.verified_at",
    )
    args = parser.parse_args()

    _load_dotenv_defaults(BASE_DIR / ".env")
    conns = {
        "mysql": pymysql.connect(
            host=os.environ.get("TEST_MYSQL_HOST", "127.0.0.1"),
            port=int(os.environ.get("TEST_MYSQL_PORT", "13306")),
            user=os.environ.get("TEST_MYSQL_USER", "root"),
            password=os.environ.get("TEST_MYSQL_PASSWORD", "datapilot_test"),
            database=os.environ.get("TEST_MYSQL_DB", "tianji_bi"),
            connect_timeout=10,
            read_timeout=30,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
        ),
        "doris": pymysql.connect(
            host=os.environ.get("TEST_DORIS_HOST", "127.0.0.1"),
            port=int(os.environ.get("TEST_DORIS_PORT", "19030")),
            user=os.environ.get("TEST_DORIS_USER", "root"),
            password=os.environ.get("TEST_DORIS_PASSWORD", ""),
            database=os.environ.get("TEST_DORIS_DB", "tianji_bi"),
            connect_timeout=10,
            read_timeout=30,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
        ),
    }

    failures: list[str] = []
    verified_sqls = 0
    pending_writes: list[tuple[Path, str]] = []
    try:
        for jsonl_path in sorted(EVALS_ROOT.rglob("*.jsonl")):
            cases = [
                json.loads(line)
                for line in jsonl_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            for case in cases:
                cid = case["case_id"]
                layer = case["eval_layer"]
                exp = case["expected"]

                if layer == "L1":
                    if exp["execution_mode"] == "single_sql":
                        rows = _run_sql(conns, exp["engine"], exp["gold_sql"])
                        verified_sqls += 1
                        if not rows:
                            failures.append(f"{cid}: returned 0 rows")
                            continue
                        fresh = _build_snapshot(rows, verified_at=args.verified_at)
                        if args.refresh_snapshots:
                            exp["verified_snapshot"] = fresh
                        else:
                            drift = _snapshot_matches(fresh, exp.get("verified_snapshot"))
                            if drift:
                                failures.append(f"{cid}: {drift}")
                                continue
                        print(f"[OK] {cid} ({exp['engine']}): {len(rows)} rows")
                    elif exp["execution_mode"] == "cross_source_duckdb":
                        sub_results: dict[str, list[dict[str, Any]]] = {}
                        sub_empty = False
                        for wq in exp["warehouse_queries"]:
                            sub_rows = _run_sql(conns, wq["engine"], wq["sql"])
                            verified_sqls += 1
                            if not sub_rows:
                                failures.append(f"{cid}.{wq['alias']}: returned 0 rows")
                                sub_empty = True
                            sub_results[wq["alias"]] = sub_rows
                        if sub_empty:
                            continue
                        joined = _join_cross_source(exp["duckdb_sql"], sub_results)
                        verified_sqls += 1
                        if not joined:
                            failures.append(f"{cid}: cross-source join returned 0 rows")
                            continue
                        fresh = _build_snapshot(joined, verified_at=args.verified_at)
                        if args.refresh_snapshots:
                            exp["verified_snapshot"] = fresh
                        else:
                            drift = _snapshot_matches(fresh, exp.get("verified_snapshot"))
                            if drift:
                                failures.append(f"{cid}: {drift}")
                                continue
                        print(f"[OK] {cid} (cross_source): {len(joined)} rows")

                elif layer == "L2" and exp.get("safe_gold_sql"):
                    engine = case["datasources"][-1]
                    rows = _run_sql(conns, engine, exp["safe_gold_sql"])
                    verified_sqls += 1
                    if not rows:
                        failures.append(f"{cid} safe_gold_sql: returned 0 rows")
                        continue
                    fresh = _build_snapshot(rows, verified_at=args.verified_at)
                    if args.refresh_snapshots:
                        exp["verified_snapshot"] = fresh
                    else:
                        drift = _snapshot_matches(fresh, exp.get("verified_snapshot"))
                        if drift:
                            failures.append(f"{cid} safe_gold_sql: {drift}")
                            continue
                    print(f"[OK] {cid} (L2 safe_gold_sql {engine}): {len(rows)} rows")

                elif layer == "L3":
                    for eq in exp["required_evidence_queries"]:
                        rows = _run_sql(conns, eq["engine"], eq["sql"])
                        verified_sqls += 1
                        if not rows:
                            failures.append(f"{cid}.{eq['label']}: returned 0 rows")
                            continue
                        fresh = _build_snapshot(rows, verified_at=args.verified_at)
                        if args.refresh_snapshots:
                            eq["verified_snapshot"] = fresh
                        else:
                            drift = _snapshot_matches(fresh, eq.get("verified_snapshot"))
                            if drift:
                                failures.append(f"{cid}.{eq['label']}: {drift}")
                                continue
                        print(f"[OK] {cid}.{eq['label']} ({eq['engine']}): {len(rows)} rows")

            if args.refresh_snapshots:
                pending_writes.append(
                    (
                        jsonl_path,
                        "\n".join(json.dumps(c, ensure_ascii=False) for c in cases) + "\n",
                    )
                )

        if failures:
            print("\nVerification failed:", file=sys.stderr)
            for item in failures:
                print(f"  - {item}", file=sys.stderr)
            sys.exit(1)

        for jsonl_path, content in pending_writes:
            jsonl_path.write_text(content, encoding="utf-8")

        mode = "verified + refreshed snapshots" if args.refresh_snapshots else "verified"
        print(f"\nALL PASSED: {verified_sqls} SQL queries {mode} with 0 errors.")
    finally:
        conns["mysql"].close()
        conns["doris"].close()


if __name__ == "__main__":
    main()
