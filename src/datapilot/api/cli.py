"""Unified DataPilot CLI entrypoint (`uv run datapilot ask ...`) reusing api/deps.py."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from datetime import date
from typing import Any

from datapilot.api.deps import build_agent_runner, build_services, close_services
from datapilot.api.schemas import serialize_value
from datapilot.api.settings import ApiSettings
from datapilot.core.errors import DataPilotError
from datapilot.data.parquet_store import LocalParquetStore, validate_session_id
from datapilot.semantic.retriever import AccessScope

__all__ = ["build_parser", "main", "parse_rls_args"]


def parse_rls_args(raw_items: Sequence[str] | None) -> dict[str, tuple[str, ...]]:
    """Parse repeatable `--rls dim=v1,v2` flags into normalized AccessScope rls_filters."""
    merged: dict[str, list[str]] = {}
    for item in raw_items or ():
        if "=" not in item:
            raise ValueError(f"--rls 参数格式无效，须为 dim=v1,v2，收到: {item!r}")
        dim_raw, vals_raw = item.split("=", 1)
        dim = dim_raw.strip().casefold()
        if not dim:
            raise ValueError(f"--rls 维度名不能为空: {item!r}")
        values = [v.strip() for v in vals_raw.split(",") if v.strip()]
        if not values:
            raise ValueError(f"--rls 维度 '{dim}' 至少需要提供一个非空授权值")
        merged.setdefault(dim, []).extend(values)
    return {dim: tuple(dict.fromkeys(vals)) for dim, vals in merged.items()}


def _parse_reference_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        raise ValueError(f"--reference-date 须为 YYYY-MM-DD 格式，收到: {raw!r}") from None


def build_parser() -> argparse.ArgumentParser:
    """Build top-level `datapilot` CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="datapilot",
        description="DataPilot enterprise read-only data analysis CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ask = sub.add_parser(
        "ask",
        help="Ask a natural-language data question through DataPilot Agent",
    )
    p_ask.add_argument("question", help="Natural-language business question")
    p_ask.add_argument("--domain", default=None, help="Optional target module domain_code")
    p_ask.add_argument(
        "--rls",
        action="append",
        default=[],
        metavar="DIM=V1,V2",
        help="Repeatable RLS filter (Fail-Closed by default when omitted)",
    )
    p_ask.add_argument(
        "--rls-bypass",
        action="store_true",
        default=False,
        help="Explicitly bypass RLS checks for local debugging (default: False)",
    )
    p_ask.add_argument(
        "--can-view-confidential",
        action="store_true",
        default=False,
        help="Allow confidential columns (default: False)",
    )
    p_ask.add_argument(
        "--no-masked",
        action="store_true",
        default=False,
        help="Disallow masked privacy columns (default allows masked columns in masked form)",
    )
    p_ask.add_argument(
        "--reference-date",
        default=None,
        metavar="YYYY-MM-DD",
        help="Override reference date (defaults to current Asia/Shanghai date)",
    )
    p_ask.add_argument(
        "--session-id",
        default=None,
        help="Optional session ID for multi-turn resume",
    )
    p_ask.add_argument(
        "--actor",
        default=None,
        help="Optional caller actor name (defaults to DATAPILOT_ACTOR or 'default')",
    )
    p_ask.add_argument(
        "--database-url",
        default=None,
        help="Override PostgreSQL DSN (defaults to DATAPILOT_DATABASE_URL)",
    )
    p_ask.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit full structured JSON result to stdout",
    )

    p_clean = sub.add_parser(
        "parquet-cleanup",
        help="Sweep expired Parquet files and empty session directories",
    )
    p_clean.add_argument(
        "--parquet-dir",
        default=None,
        help="Override Parquet directory (defaults to DATAPILOT_PARQUET_DIR)",
    )
    p_clean.add_argument(
        "--ttl-hours",
        type=int,
        default=None,
        help="Override TTL in hours (defaults to DATAPILOT_PARQUET_TTL_HOURS)",
    )
    p_clean.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit structured JSON summary to stdout",
    )
    return parser


async def _run_ask(args: argparse.Namespace) -> dict[str, Any]:
    rls_filters = parse_rls_args(args.rls)
    ref_date = _parse_reference_date(args.reference_date)
    scope = AccessScope(
        can_view_masked=not args.no_masked,
        can_view_confidential=bool(args.can_view_confidential),
        rls_filters=rls_filters,
        rls_bypass=bool(args.rls_bypass),
    )

    actor = (args.actor or os.environ.get("DATAPILOT_ACTOR") or "default").strip() or "default"
    validated_sid = validate_session_id(args.session_id) if args.session_id is not None else None
    settings = ApiSettings(database_url=args.database_url) if args.database_url else ApiSettings()
    services = build_services(settings, require_llm=True)
    try:
        runner = build_agent_runner(services)
        result = await runner.run(
            args.question,
            access_scope=scope,
            domain_code=args.domain,
            reference_date=ref_date,
            session_id=validated_sid,
            actor=actor,
        )
    finally:
        await close_services(services)

    return {
        "session_id": result.session_id,
        "answer": result.answer,
        "model": result.model,
        "steps": result.steps,
        "grounding_passed": result.grounding_passed,
        "grounding_severity": result.grounding_severity,
        "grounding_retries": result.grounding_retries,
        "grounding_fallback_used": result.grounding_fallback_used,
        "brake_triggered": result.brake_triggered,
        "data_objects": serialize_value(result.data_objects),
        "events": serialize_value(result.events),
        "usage": {
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
        },
    }


def _run_async(coro: Any) -> Any:
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint registered as `datapilot` in pyproject.toml [project.scripts]."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "ask":
            payload = _run_async(_run_ask(args))
            if args.as_json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                print(payload["answer"])
                objs = payload["data_objects"]
                if objs:
                    obj_summary = ", ".join(
                        f"{o['obj_id']}({o['row_count']}行,{o['lane']}标)" for o in objs
                    )
                    print(f"\n[DataObjects] {obj_summary}")
                usage = payload["usage"]
                print(
                    f"[Meta] session={payload['session_id']} model={payload['model']} "
                    f"steps={payload['steps']} "
                    f"grounding={'PASS' if payload['grounding_passed'] else 'FALLBACK'} "
                    f"tokens={usage['total_tokens']}"
                )
            return 0
        if args.command == "parquet-cleanup":
            settings = ApiSettings()
            target_dir = args.parquet_dir or settings.parquet_dir
            ttl_hours = args.ttl_hours if args.ttl_hours is not None else settings.parquet_ttl_hours
            store = LocalParquetStore(target_dir, ttl_hours=ttl_hours)
            removed = store.sweep_expired(ttl_hours=ttl_hours)
            summary = {
                "parquet_dir": str(store.base_dir),
                "ttl_hours": ttl_hours,
                "removed_files": removed,
            }
            if args.as_json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Parquet 清理完成: 目录={summary['parquet_dir']} "
                    f"TTL={ttl_hours}h 已清理文件数={removed}"
                )
            return 0
    except (DataPilotError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
