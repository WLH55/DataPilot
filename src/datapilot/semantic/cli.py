"""Thin local CLI for semantic asset linting, impact analysis, YAML I/O, and releases."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.core.errors import DataPilotError
from datapilot.db.tables import normalize_psycopg_url
from datapilot.semantic.assets import AssetType
from datapilot.semantic.store import SemanticAssetStore


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--database-url",
        default=argparse.SUPPRESS,
        help="PostgreSQL DSN (defaults to DATAPILOT_DATABASE_URL)",
    )
    common.add_argument(
        "--actor",
        default=argparse.SUPPRESS,
        help="Actor recorded on writes (defaults to DATAPILOT_ACTOR)",
    )

    parser = argparse.ArgumentParser(
        prog="python -m datapilot.semantic",
        description="DataPilot semantic-layer governance CLI",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="Incremental YAML import", parents=[common])
    p_import.add_argument("path", type=Path, help="YAML file or directory path")
    p_import.add_argument("--dry-run", action="store_true", help="Preview diffs without writing")

    p_export = sub.add_parser("export", help="Export a module to YAML", parents=[common])
    p_export.add_argument("--domain", required=True, help="Module domain_code")
    p_export.add_argument(
        "--output", type=Path, default=None, help="Output YAML path (else stdout)"
    )
    p_export.add_argument("--include-disabled", action="store_true", help="Include disabled assets")

    p_lint = sub.add_parser("lint", help="Run 4 pre-publish static lint checks", parents=[common])
    p_lint.add_argument("--domain", required=True, help="Module domain_code")

    p_impact = sub.add_parser("impact", help="Analyze downstream impact", parents=[common])
    p_impact.add_argument(
        "--type",
        dest="asset_type",
        choices=("table", "column", "metric"),
        required=True,
        help="Target asset type",
    )
    p_impact.add_argument("--target", required=True, help="Target asset_key")

    p_publish = sub.add_parser(
        "publish", help="Lint and publish a module snapshot", parents=[common]
    )
    p_publish.add_argument("--domain", required=True, help="Module domain_code")

    p_rollback = sub.add_parser(
        "rollback", help="Switch active release pointer to a historical version", parents=[common]
    )
    p_rollback.add_argument("--domain", required=True, help="Module domain_code")
    p_rollback.add_argument("--version", type=int, required=True, help="Target version number")

    return parser


def _resolve_db_url(args: argparse.Namespace) -> str:
    url = getattr(args, "database_url", None) or os.environ.get("DATAPILOT_DATABASE_URL", "")
    if not url.strip():
        raise ValueError("缺少数据库连接串：请传入 --database-url 或设置 DATAPILOT_DATABASE_URL")
    return normalize_psycopg_url(url.strip())


def _resolve_actor(args: argparse.Namespace) -> str:
    actor = getattr(args, "actor", None) or os.environ.get("DATAPILOT_ACTOR", "")
    if not actor.strip():
        raise ValueError("缺少操作人：请传入 --actor 或设置 DATAPILOT_ACTOR")
    return actor.strip()


async def _dispatch(args: argparse.Namespace) -> int:
    db_url = _resolve_db_url(args)
    actor: str | None = None
    if args.command in ("publish", "rollback") or (args.command == "import" and not args.dry_run):
        actor = _resolve_actor(args)

    engine = create_async_engine(db_url)
    store = SemanticAssetStore(engine)
    try:
        if args.command == "import":
            plan = await store.import_yaml(args.path, actor=actor, dry_run=args.dry_run)
            mode = "预览(dry-run)" if args.dry_run else "已提交"
            print(
                f"YAML 导入{mode}: 新增 {len(plan.created)} / 内容变更 {len(plan.updated)} / "
                f"状态变更 {len(plan.status_changes)} / 无变化 {len(plan.unchanged)}"
            )
            for item in plan.created:
                print(f"  + {item.asset_type.value}|{item.asset_key}")
            for diff in plan.updated:
                fields = ", ".join(diff.changed_fields)
                print(f"  ~ {diff.item.asset_type.value}|{diff.item.asset_key} [{fields}]")
            for sc in plan.status_changes:
                print(
                    f"  ! {sc.item.asset_type.value}|{sc.item.asset_key} "
                    f"({sc.old_status} -> {sc.new_status})"
                )
            for warn_item in plan.disabled_warnings:
                print(
                    f"  [提醒: 保持停用不自动复活] "
                    f"{warn_item.asset_type.value}|{warn_item.asset_key}"
                )
            return 0

        if args.command == "export":
            content = await store.export_domain_yaml(
                args.domain, include_disabled=args.include_disabled
            )
            if args.output is not None:
                args.output.write_text(content, encoding="utf-8")
                print(f"已导出模块 {args.domain} 至 {args.output}")
            else:
                sys.stdout.write(content)
            return 0

        if args.command == "lint":
            report = await store.lint_domain(args.domain)
            print(
                f"体检模块 {args.domain}: 红牌 {len(report.errors)} / 黄牌 {len(report.warnings)}"
            )
            for issue in report.issues:
                tag = "ERROR" if issue.severity == "error" else "WARN "
                print(f"  [{tag}] ({issue.code}) {issue.message}")
            return 1 if report.has_errors else 0

        if args.command == "impact":
            impact_report = await store.analyze_impact(AssetType(args.asset_type), args.target)
            print(
                f"影响面 {impact_report.target_type.value}|{impact_report.target_key}: "
                f"共 {len(impact_report.items)} 项"
            )
            for entry in impact_report.items:
                rel = "直接" if entry.direct else "传递"
                print(f"  [{rel}] {entry.asset_type.value}|{entry.asset_key} - {entry.reason}")
            return 0

        if args.command == "publish":
            assert actor is not None
            snap = await store.publish(args.domain, actor=actor)
            print(f"发布成功: {snap.domain_code} v{snap.version} (release_id={snap.release_id})")
            return 0

        if args.command == "rollback":
            assert actor is not None
            snap = await store.rollback(args.domain, args.version, actor=actor)
            print(f"回滚成功: {snap.domain_code} -> v{snap.version} (release_id={snap.release_id})")
            return 0

        raise ValueError(f"未知命令: {args.command}")
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        return asyncio.run(_dispatch(args))
    except DataPilotError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        issues = getattr(exc, "issues", ())
        for issue in issues:
            print(f"  - {issue}", file=sys.stderr)
        return 1
    except (ValueError, OSError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
