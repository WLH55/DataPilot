"""Dev/test workbench seed CLI for default RBAC roles, bootstrap admin, and demo accounts.

Reads PostgreSQL URL, environment, and demo password strictly from environment variables
or CLI flags (ZERO hardcoded credentials). Refuses demo seeding in staging/prod.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from datapilot.api.bootstrap import bootstrap_initial_admin, seed_demo_accounts
from datapilot.api.config import ApiSettings
from datapilot.api.rbac import RoleTableGrantRecord
from datapilot.api.store import WorkbenchStore
from datapilot.core.errors import FailClosedError
from datapilot.db import DatabasePool, DatabaseSettings, ensure_compatible_event_loop_policy
from datapilot.semantic import SemanticStore
from datapilot.semantic.models import TableCatalogEntry

_ADS_KEYWORDS = ("ads", "ad_", "campaign", "channel", "google", "spend", "cost", "click")
_SUB_KEYWORDS = ("sub", "member", "order", "vip", "billing", "payment", "revenue", "retention")


def _load_env_file_if_given(env_file: Path | None) -> None:
    if env_file is None:
        return
    if not env_file.is_file():
        raise FileNotFoundError(f"Env file does not exist: {env_file}")
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        clean_key = key.strip()
        clean_val = val.strip().strip('"').strip("'")
        if clean_key and clean_key not in os.environ:
            os.environ[clean_key] = clean_val


def _generic_default_grants() -> dict[str, list[RoleTableGrantRecord]]:
    ads_cols = (
        "stat_date",
        "country",
        "campaign_id",
        "campaign_name",
        "channel",
        "cost",
        "impressions",
        "clicks",
        "conversions",
    )
    sub_cols = (
        "stat_date",
        "country",
        "plan_tier",
        "active_subscribers",
        "new_subscribers",
        "churned_subscribers",
        "mrr",
    )
    return {
        "admin_analyst": [
            RoleTableGrantRecord(
                table_fqn="fact_ad_spend",
                allowed_columns=ads_cols,
                allow_all_rows=True,
            ),
            RoleTableGrantRecord(
                table_fqn="fact_subscriptions",
                allowed_columns=sub_cols,
                allow_all_rows=True,
            ),
        ],
        "growth_analyst": [
            RoleTableGrantRecord(
                table_fqn="fact_ad_spend",
                allowed_columns=ads_cols,
                required_rls_columns=("country",),
                allow_all_rows=False,
            ),
        ],
        "subscription_analyst": [
            RoleTableGrantRecord(
                table_fqn="fact_subscriptions",
                allowed_columns=sub_cols,
                required_rls_columns=("country",),
                allow_all_rows=False,
            ),
        ],
        "viewer": [
            RoleTableGrantRecord(
                table_fqn="fact_ad_spend",
                allowed_columns=("stat_date", "country", "channel", "cost", "clicks"),
                required_rls_columns=("country",),
                allow_all_rows=False,
            ),
        ],
    }


def _build_grants_from_semantic_tables(
    tables: Sequence[TableCatalogEntry],
) -> dict[str, list[RoleTableGrantRecord]]:
    valid_tables = [
        tbl
        for tbl in tables
        if tbl.status in {"certified", "draft"} and any(not col.is_forbidden for col in tbl.columns)
    ]
    if not valid_tables:
        return _generic_default_grants()

    admin_grants: list[RoleTableGrantRecord] = []
    growth_grants: list[RoleTableGrantRecord] = []
    sub_grants: list[RoleTableGrantRecord] = []
    viewer_grants: list[RoleTableGrantRecord] = []

    for tbl in sorted(valid_tables, key=lambda item: item.table_fqn):
        allowed = tuple(col.column_name for col in tbl.columns if not col.is_forbidden)
        pii = tuple(col.column_name for col in tbl.columns if col.is_pii and not col.is_forbidden)
        non_pii = tuple(col for col in allowed if col not in pii)
        if not allowed:
            continue

        has_country = "country" in allowed
        req_rls = ("country",) if has_country else ()
        allow_all_for_dim = tbl.table_role == "dimension" and not has_country

        admin_grants.append(
            RoleTableGrantRecord(
                table_fqn=tbl.table_fqn,
                allowed_columns=allowed,
                pii_columns=pii,
                allow_all_rows=True,
            )
        )

        haystack = f"{tbl.table_fqn} {tbl.display_name} {tbl.description}".lower()
        is_ads = any(kw in haystack for kw in _ADS_KEYWORDS)
        is_sub = any(kw in haystack for kw in _SUB_KEYWORDS)

        if is_ads or allow_all_for_dim:
            growth_grants.append(
                RoleTableGrantRecord(
                    table_fqn=tbl.table_fqn,
                    allowed_columns=allowed,
                    pii_columns=pii,
                    required_rls_columns=req_rls,
                    allow_all_rows=allow_all_for_dim,
                )
            )
        if is_sub or allow_all_for_dim:
            sub_grants.append(
                RoleTableGrantRecord(
                    table_fqn=tbl.table_fqn,
                    allowed_columns=allowed,
                    pii_columns=pii,
                    required_rls_columns=req_rls,
                    allow_all_rows=allow_all_for_dim,
                )
            )
        if non_pii:
            viewer_grants.append(
                RoleTableGrantRecord(
                    table_fqn=tbl.table_fqn,
                    allowed_columns=non_pii[:12],
                    pii_columns=pii,
                    required_rls_columns=req_rls,
                    allow_all_rows=allow_all_for_dim,
                )
            )

    if not growth_grants:
        growth_grants = [
            RoleTableGrantRecord(
                table_fqn=g.table_fqn,
                allowed_columns=g.allowed_columns,
                pii_columns=g.pii_columns,
                required_rls_columns=("country",) if "country" in g.allowed_columns else (),
                allow_all_rows="country" not in g.allowed_columns,
            )
            for g in admin_grants
        ]
    if not sub_grants:
        sub_grants = list(growth_grants)

    return {
        "admin_analyst": admin_grants,
        "growth_analyst": growth_grants,
        "subscription_analyst": sub_grants,
        "viewer": viewer_grants,
    }


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Seed DataPilot default RBAC roles, bootstrap admin, and dev demo accounts."
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional .env file to load unset DATAPILOT_* environment variables from.",
    )
    parser.add_argument(
        "--demo-password",
        default=None,
        help="Demo account password (falls back to DATAPILOT_DEMO_PASSWORD env var; required).",
    )
    return parser.parse_args(list(argv) if argv is not None else None)


async def _run_seed(demo_password: str) -> int:
    db_settings = DatabaseSettings()
    api_settings = ApiSettings()
    pool = DatabasePool(db_settings)
    try:
        semantic_store = SemanticStore(pool.engine)
        bundle = await semantic_store.export_bundle()
        grants_by_role = _build_grants_from_semantic_tables(bundle.tables)

        store = WorkbenchStore(pool.engine)
        admin_user = await bootstrap_initial_admin(
            store,
            api_settings,
            table_grants_by_role=grants_by_role,
        )
        hints = await seed_demo_accounts(
            store,
            api_settings,
            demo_password=demo_password,
            table_grants_by_role=grants_by_role,
        )
    finally:
        await pool.dispose()

    print(f"Environment: {api_settings.app_env}")
    print(f"Database: {db_settings.redacted_url()}")
    print(f"Configured roles: {', '.join(sorted(grants_by_role))}")
    if admin_user is not None:
        print(f"Bootstrap admin ensured: {admin_user.email}")
    print("Seeded demo accounts:")
    for hint in hints:
        print(f"  - {hint.email} ({hint.role_label} | {hint.scope_summary})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.env_file:
        _load_env_file_if_given(Path(args.env_file))

    demo_password = (
        str(args.demo_password).strip()
        if args.demo_password
        else os.environ.get("DATAPILOT_DEMO_PASSWORD", "").strip()
    )
    if not demo_password:
        print(
            "Error: demo password is required via --demo-password or DATAPILOT_DEMO_PASSWORD.",
            file=sys.stderr,
        )
        return 2

    ensure_compatible_event_loop_policy()
    try:
        return asyncio.run(_run_seed(demo_password))
    except (FailClosedError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
