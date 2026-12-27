"""Thin local CLI for semantic asset linting, impact analysis, YAML I/O, and releases."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.core.errors import DataPilotError
from datapilot.core.security import generate_fernet_key
from datapilot.data.adapters import DatasourceOptions
from datapilot.db.tables import normalize_psycopg_url
from datapilot.semantic.assets import AssetType
from datapilot.semantic.store import SemanticAssetStore
from datapilot.semantic.warehouse_store import DatasourceInput, WarehouseSyncStore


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

    sub.add_parser("generate-key", help="Generate a fresh Fernet master key")

    p_ds_set = sub.add_parser(
        "datasource-set",
        help="Register or update a read-only warehouse datasource",
        parents=[common],
        allow_abbrev=False,
    )
    p_ds_set.add_argument("--code", required=True, help="Datasource code (e.g. doris_main)")
    p_ds_set.add_argument("--name", required=True, help="Human-readable datasource name")
    p_ds_set.add_argument(
        "--engine", choices=("doris", "mysql"), required=True, help="Warehouse engine type"
    )
    p_ds_set.add_argument("--host", required=True, help="Warehouse host")
    p_ds_set.add_argument("--port", type=int, required=True, help="Warehouse port")
    p_ds_set.add_argument("--database", required=True, help="Default database name")
    p_ds_set.add_argument("--username", required=True, help="Read-only service username")
    pw_group = p_ds_set.add_mutually_exclusive_group()
    pw_group.add_argument(
        "--password-env",
        default=None,
        help="Environment variable name holding the datasource password",
    )
    pw_group.add_argument(
        "--empty-password",
        action="store_true",
        help="Use an empty password (e.g. local test container)",
    )
    p_ds_set.add_argument("--query-timeout", type=int, default=None, help="Query timeout seconds")
    p_ds_set.add_argument(
        "--exec-mem-limit", type=int, default=None, help="Doris exec_mem_limit bytes"
    )
    p_ds_set.add_argument("--workload-group", default=None, help="Optional Doris workload_group")

    p_ds_list = sub.add_parser(
        "datasource-list", help="List registered datasources without credentials", parents=[common]
    )
    p_ds_list.add_argument("--include-disabled", action="store_true", help="Include disabled rows")

    p_ds_dis = sub.add_parser(
        "datasource-disable", help="Disable a registered datasource", parents=[common]
    )
    p_ds_dis.add_argument("--code", required=True, help="Datasource code")

    p_ds_en = sub.add_parser(
        "datasource-enable", help="Enable a registered datasource", parents=[common]
    )
    p_ds_en.add_argument("--code", required=True, help="Datasource code")

    p_sync = sub.add_parser(
        "sync", help="Preview or sync table and column metadata from warehouse", parents=[common]
    )
    p_sync.add_argument("--datasource", required=True, help="Datasource code")
    p_sync.add_argument("--database", default=None, help="Override target database name")
    p_sync.add_argument(
        "--table",
        dest="tables",
        action="append",
        default=None,
        help="Exact table name (repeatable)",
    )
    p_sync.add_argument(
        "--prefix",
        dest="prefixes",
        action="append",
        default=None,
        help="Table name prefix filter (repeatable)",
    )
    p_sync.add_argument(
        "--all-tables", action="store_true", help="Explicitly sync all tables in the database"
    )
    p_sync.add_argument("--dry-run", action="store_true", help="Preview diffs without writing PG")

    p_wm = sub.add_parser(
        "watermark", help="Probe MAX(partition_column) latest data dates", parents=[common]
    )
    p_wm.add_argument("--domain", default=None, help="Module domain_code")
    p_wm.add_argument(
        "--table",
        dest="table_refs",
        action="append",
        default=None,
        help="Target table_ref (repeatable)",
    )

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


def _resolve_datasource_password(args: argparse.Namespace) -> str:
    if args.empty_password:
        return ""
    if args.password_env:
        env_name = str(args.password_env).strip()
        if env_name not in os.environ:
            raise ValueError(f"环境变量未设置: {env_name}")
        return os.environ[env_name]
    return getpass.getpass("请输入数据源只读密码: ")


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "generate-key":
        print(generate_fernet_key())
        return 0

    db_url = _resolve_db_url(args)
    actor: str | None = None
    needs_actor = args.command in (
        "publish",
        "rollback",
        "datasource-set",
        "datasource-disable",
        "datasource-enable",
    ) or (args.command in ("import", "sync") and not args.dry_run)
    if needs_actor:
        actor = _resolve_actor(args)

    engine = create_async_engine(db_url)
    store = SemanticAssetStore(engine)
    wh_store = WarehouseSyncStore(engine)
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

        if args.command == "datasource-set":
            assert actor is not None
            password = _resolve_datasource_password(args)
            opts_dict: dict[str, object] = {}
            if args.query_timeout is not None:
                opts_dict["query_timeout_sec"] = args.query_timeout
            if args.exec_mem_limit is not None:
                opts_dict["exec_mem_limit"] = args.exec_mem_limit
            if args.workload_group is not None:
                opts_dict["workload_group"] = args.workload_group
            ds_input = DatasourceInput(
                code=args.code,
                name=args.name,
                engine=args.engine,
                host=args.host,
                port=args.port,
                database_name=args.database,
                username=args.username,
                password=password,
                options=DatasourceOptions.model_validate(opts_dict),
            )
            saved = await wh_store.upsert_datasource(ds_input, actor=actor)
            print(
                f"数据源已保存: {saved.code} ({saved.engine}) "
                f"{saved.host}:{saved.port}/{saved.database_name} [{saved.status}]"
            )
            return 0

        if args.command == "datasource-list":
            rows = await wh_store.list_datasources(include_disabled=args.include_disabled)
            print(f"数据源列表: 共 {len(rows)} 个")
            for ds in rows:
                print(
                    f"  - {ds.code} | {ds.engine} | {ds.host}:{ds.port}/{ds.database_name} "
                    f"| user={ds.username} | {ds.status}"
                )
            return 0

        if args.command == "datasource-disable":
            assert actor is not None
            ds = await wh_store.disable_datasource(args.code, actor=actor)
            print(f"数据源已停用: {ds.code} [{ds.status}]")
            return 0

        if args.command == "datasource-enable":
            assert actor is not None
            ds = await wh_store.enable_datasource(args.code, actor=actor)
            print(f"数据源已启用: {ds.code} [{ds.status}]")
            return 0

        if args.command == "sync":
            sync_plan = await wh_store.sync_tables(
                args.datasource,
                database=args.database,
                tables=args.tables,
                prefixes=args.prefixes,
                all_tables=args.all_tables,
                actor=actor,
                dry_run=args.dry_run,
            )
            mode = "预览(dry-run)" if args.dry_run else "已提交"
            print(
                f"数仓同步{mode} ({sync_plan.datasource_code}.{sync_plan.database_name}): "
                f"命中表 {len(sync_plan.tables)} / 新建表初稿 {len(sync_plan.created_tables)} / "
                f"新建列初稿 {len(sync_plan.created_columns)} / "
                f"停用消失列 {len(sync_plan.columns_to_disable)}"
            )
            for tbl_diff in sync_plan.tables:
                print(
                    f"  * {tbl_diff.table_ref}: 新列 +{len(tbl_diff.draft_columns)}, "
                    f"保留 {tbl_diff.preserved_column_count}, "
                    f"停用 -{len(tbl_diff.columns_to_disable)}"
                )
            return 0

        if args.command == "watermark":
            results = await wh_store.refresh_watermarks(
                domain_code=args.domain,
                table_refs=args.table_refs,
            )
            print(f"水位线探测完成: 共 {len(results)} 张表")
            for res in results:
                if res.skipped:
                    print(f"  - {res.table_ref}: 跳过(未配置分区列)")
                else:
                    print(
                        f"  - {res.table_ref} ({res.partition_column}): "
                        f"{res.watermark_date or 'NULL(空表)'}"
                    )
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
