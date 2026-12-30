"""Thin local CLI for semantic asset linting, impact analysis, YAML I/O, and releases."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pymysql
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from datapilot.core.env import load_env_mapping
from datapilot.core.errors import DataPilotError, NotFoundError
from datapilot.core.security import SECRET_KEYS_ENV, PasswordCipher, generate_fernet_key
from datapilot.data.adapters import CostCheckConfig, DatasourceOptions
from datapilot.data.executor import SafeQueryExecutor
from datapilot.data.guardrails import GuardrailConfig, GuardrailContext, SqlGuardrail
from datapilot.db.tables import normalize_psycopg_url
from datapilot.llm.embedding import EmbeddingClient, EmbeddingConfig, OpenAIEmbeddingClient
from datapilot.semantic.assets import AssetType
from datapilot.semantic.embeddings import EmbeddingSyncResult
from datapilot.semantic.retriever import AccessScope, BlockedAssetNotice, SemanticRetriever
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

    p_sync_emb = sub.add_parser(
        "sync-embeddings",
        help="Incrementally sync semantic_embeddings for a published module",
        parents=[common],
    )
    p_sync_emb.add_argument("--domain", required=True, help="Module domain_code")

    p_rebuild_emb = sub.add_parser(
        "rebuild-embeddings",
        help="Force-rebuild semantic_embeddings for one module or all published modules",
        parents=[common],
    )
    p_rebuild_emb.add_argument(
        "--domain",
        default=None,
        help="Optional module domain_code (omitted rebuilds all published modules)",
    )

    p_retrieve = sub.add_parser(
        "retrieve",
        help="Debug online hybrid retrieval, module locking, and local join routing",
        parents=[common],
    )
    p_retrieve.add_argument("--query", required=True, help="Natural language question")
    p_retrieve.add_argument("--domain", default=None, help="Optional explicit domain_code")

    p_expand = sub.add_parser(
        "expand-table",
        help="Expand one table's full non-PII columns, watermark, rules, and 1-hop joins",
        parents=[common],
    )
    p_expand.add_argument("--domain", required=True, help="Module domain_code")
    p_expand.add_argument("--table", required=True, help="Target table_ref")

    p_jpaths = sub.add_parser(
        "join-paths",
        help="Enumerate candidate legal join paths between two tables",
        parents=[common],
    )
    p_jpaths.add_argument("--domain", required=True, help="Module domain_code")
    p_jpaths.add_argument("--from", dest="from_table", required=True, help="Source table_ref")
    p_jpaths.add_argument("--to", dest="to_table", required=True, help="Target table_ref")
    p_jpaths.add_argument("--max-hops", type=int, default=5, help="Maximum hop count (default 5)")
    p_jpaths.add_argument("--max-paths", type=int, default=5, help="Max paths per page")
    p_jpaths.add_argument("--offset", type=int, default=0, help="Pagination offset")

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

    p_probe_join = sub.add_parser(
        "probe-join",
        help="Probe live JOIN key uniqueness and fan-out risk",
        parents=[common],
    )
    p_probe_join.add_argument("--join-key", required=True, help="JoinAsset asset_key")

    p_smoke = sub.add_parser(
        "smoke",
        help="Run 1-day partition smoke preview for changed metrics before publishing",
        parents=[common],
    )
    p_smoke.add_argument("--domain", required=True, help="Module domain_code")

    p_drift_check = sub.add_parser(
        "drift-check",
        help="Run lightweight INFORMATION_SCHEMA drift patrol",
        parents=[common],
    )
    p_drift_check.add_argument("--datasource", default=None, help="Filter by datasource code")
    p_drift_check.add_argument(
        "--table",
        dest="table_refs",
        action="append",
        default=None,
        help="Filter by specific table_ref (repeatable)",
    )

    p_drift_list = sub.add_parser(
        "drift-list",
        help="List column-level schema drift issues",
        parents=[common],
    )
    p_drift_list.add_argument("--domain", default=None, help="Filter by module domain_code")
    p_drift_list.add_argument(
        "--include-resolved",
        action="store_true",
        help="Include historically resolved drift issues",
    )

    def _add_sql_guard_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument("--domain", required=True, help="Module domain_code")
        sql_group = subparser.add_mutually_exclusive_group(required=True)
        sql_group.add_argument("--sql", default=None, help="SQL query string to check or run")
        sql_group.add_argument("--sql-file", type=Path, default=None, help="Path to SQL file")
        subparser.add_argument(
            "--table",
            dest="table_refs",
            action="append",
            default=None,
            help="Restrict visible table_ref whitelist (repeatable)",
        )
        subparser.add_argument(
            "--rls",
            dest="rls_items",
            action="append",
            default=None,
            help="RLS filter in 'dimension=val1,val2' format (repeatable)",
        )
        subparser.add_argument(
            "--rls-bypass",
            action="store_true",
            help="Explicit admin bypass for row-level security filters",
        )
        subparser.add_argument(
            "--hide-masked",
            action="store_true",
            help="Disallow querying privacy='masked' columns",
        )
        subparser.add_argument(
            "--allow-confidential",
            action="store_true",
            help="Allow querying privacy='confidential' columns",
        )
        subparser.add_argument(
            "--max-span-days",
            type=int,
            default=366,
            help="Maximum partition date span in days (default: 366)",
        )

    p_check_sql = sub.add_parser(
        "check-sql",
        help="Run Gate-2 offline AST guardrails and print rewritten RLS SQL",
        parents=[common],
    )
    _add_sql_guard_args(p_check_sql)
    p_check_sql.add_argument(
        "--dialect",
        default="doris",
        help="SQL dialect for AST parsing (default: doris)",
    )

    p_run_sql = sub.add_parser(
        "run-sql",
        help="Run all 5 SQL guardrails, execute on warehouse, and print Chinese translated result",
        parents=[common],
    )
    _add_sql_guard_args(p_run_sql)
    p_run_sql.add_argument("--datasource", required=True, help="Target read-only datasource code")
    p_run_sql.add_argument(
        "--max-rows",
        type=int,
        default=100,
        help="Maximum rows fetched from warehouse (default: 100)",
    )
    p_run_sql.add_argument(
        "--max-partitions",
        type=int,
        default=None,
        help="Override Doris EXPLAIN max hit partitions (defaults to --max-span-days)",
    )
    p_run_sql.add_argument(
        "--max-mysql-full-scan-rows",
        type=int,
        default=100_000,
        help="Override MySQL EXPLAIN full table scan row limit (default: 100000)",
    )

    return parser


def _resolve_db_url(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    url = getattr(args, "database_url", None) or env.get("DATAPILOT_DATABASE_URL", "")
    if not url.strip():
        raise ValueError("缺少数据库连接串：请传入 --database-url 或设置 DATAPILOT_DATABASE_URL")
    return normalize_psycopg_url(url.strip())


def _resolve_actor(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    actor = getattr(args, "actor", None) or env.get("DATAPILOT_ACTOR", "")
    if not actor.strip():
        raise ValueError("缺少操作人：请传入 --actor 或设置 DATAPILOT_ACTOR")
    return actor.strip()


def _resolve_datasource_password(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    if args.empty_password:
        return ""
    if args.password_env:
        env_name = str(args.password_env).strip()
        if env_name not in env:
            raise ValueError(f"环境变量未设置: {env_name}")
        return env[env_name]
    return getpass.getpass("请输入数据源只读密码: ")


def _build_optional_embedder(
    *,
    required: bool,
    env: Mapping[str, str],
) -> EmbeddingClient | None:
    config = EmbeddingConfig.from_env(required=required, env=env)
    if config is None:
        return None
    return OpenAIEmbeddingClient(config)


def _parse_rls_filters(items: Sequence[str] | None) -> dict[str, tuple[str, ...]]:
    parsed: dict[str, list[str]] = {}
    for raw in items or ():
        if "=" not in raw:
            raise ValueError(f"--rls 参数格式须为 '维度=值1,值2'，收到: {raw!r}")
        dim, vals = raw.split("=", 1)
        dim_clean = dim.strip().casefold()
        if not dim_clean:
            raise ValueError(f"--rls 维度名不能为空: {raw!r}")
        val_list = [v.strip() for v in vals.split(",") if v.strip()]
        parsed.setdefault(dim_clean, []).extend(val_list)
    return {k: tuple(dict.fromkeys(v)) for k, v in parsed.items()}


def _resolve_sql_text(args: argparse.Namespace) -> str:
    if args.sql is not None:
        return str(args.sql)
    if args.sql_file is not None:
        return Path(args.sql_file).read_text(encoding="utf-8")
    raise ValueError("必须提供 --sql 或 --sql-file")


async def _load_guardrail_context_for_cli(
    store: SemanticAssetStore,
    wh_store: WarehouseSyncStore,
    args: argparse.Namespace,
) -> GuardrailContext:
    snap = await store.get_active_release(args.domain)
    if snap is None:
        raise NotFoundError(f"模块 '{args.domain}' 尚未发布生效版本")
    rls_filters = _parse_rls_filters(args.rls_items)
    scope = AccessScope(
        allowed_table_refs=frozenset(args.table_refs) if args.table_refs else None,
        can_view_masked=not args.hide_masked,
        can_view_confidential=args.allow_confidential,
        rls_filters=rls_filters,
        rls_bypass=args.rls_bypass,
    )
    table_refs = [tbl.table_ref for tbl in snap.package.tables]
    states = await wh_store.list_table_states(table_refs=table_refs)
    watermarks = {s.table_ref: s.watermark_date for s in states if s.watermark_date}
    drifts = await wh_store.list_drift_issues(domain_code=args.domain, include_resolved=False)
    blocked = [
        BlockedAssetNotice(
            asset_type=d.asset_type,
            asset_key=d.asset_key,
            table_ref=d.table_ref,
            column_name=d.column_name,
            drift_kind=d.drift_kind,
            detail=d.detail,
        )
        for d in drifts
    ]
    return GuardrailContext.from_release_package(
        snap.package,
        access_scope=scope,
        visible_table_refs=args.table_refs,
        watermarks=watermarks,
        blocked_assets=blocked,
    )


def _print_embedding_sync(res: EmbeddingSyncResult) -> None:
    if res.status == "skipped":
        if res.stale_skipped:
            print(f"  向量同步: 已跳过(模块 {res.domain_code} 已有更新版本生效)")
        else:
            print("  向量同步: 已跳过(未配置 Embedding 服务)")
        return
    if res.status == "failed":
        model_part = f" ({res.model_name})" if res.model_name else ""
        print(f"  [警告] 向量同步失败{model_part}: {res.error}")
        print(
            "  提示: 发布/回滚已生效，可稍后运行 "
            f"python -m datapilot.semantic sync-embeddings --domain {res.domain_code} 补刷"
        )
        return
    print(
        f"  向量同步成功 ({res.model_name}): "
        f"新算 {res.embedded_count} (调模型 {res.api_text_count} 条) / "
        f"复用 {res.reused_count} / 未变跳过 {res.unchanged_count} / 清理 {res.deleted_count}"
    )


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "generate-key":
        print(generate_fernet_key())
        return 0

    effective_env = load_env_mapping()
    db_url = _resolve_db_url(args, effective_env)
    actor: str | None = None
    needs_actor = args.command in (
        "publish",
        "rollback",
        "datasource-set",
        "datasource-disable",
        "datasource-enable",
    ) or (args.command in ("import", "sync") and not args.dry_run)
    if needs_actor:
        actor = _resolve_actor(args, effective_env)

    cipher: PasswordCipher | None = None
    if effective_env.get(SECRET_KEYS_ENV, "").strip():
        cipher = PasswordCipher.from_env(env=effective_env)

    embedder: EmbeddingClient | None = None
    engine = create_async_engine(db_url)
    try:
        if args.command in ("publish", "rollback", "retrieve"):
            embedder = _build_optional_embedder(required=False, env=effective_env)
        elif args.command in ("sync-embeddings", "rebuild-embeddings"):
            embedder = _build_optional_embedder(required=True, env=effective_env)
        store = SemanticAssetStore(engine, embedder=embedder)
        wh_store = WarehouseSyncStore(engine, cipher=cipher)
        retriever = SemanticRetriever(engine, embedder=embedder)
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
            if snap.embedding_sync is not None:
                _print_embedding_sync(snap.embedding_sync)
            return 0

        if args.command == "rollback":
            assert actor is not None
            snap = await store.rollback(args.domain, args.version, actor=actor)
            print(f"回滚成功: {snap.domain_code} -> v{snap.version} (release_id={snap.release_id})")
            if snap.embedding_sync is not None:
                _print_embedding_sync(snap.embedding_sync)
            return 0

        if args.command == "sync-embeddings":
            sync_res = await store.sync_embeddings(args.domain)
            print(f"增量向量同步 ({sync_res.domain_code}):")
            _print_embedding_sync(sync_res)
            return 1 if sync_res.stale_skipped else 0

        if args.command == "rebuild-embeddings":
            rebuild_results, orphan_deleted = await store.rebuild_embeddings(args.domain)
            scope_label = args.domain if args.domain is not None else "全部已发布模块"
            has_stale = any(item.stale_skipped for item in rebuild_results)
            status_word = "部分跳过(存在并发发布)" if has_stale else "完成"
            print(
                f"全量向量重建{status_word} ({scope_label}): "
                f"重建模块 {len(rebuild_results)} 个 / 清理孤立行 {orphan_deleted} 条"
            )
            for sync_res in rebuild_results:
                print(f"  * {sync_res.domain_code}:")
                _print_embedding_sync(sync_res)
            return 1 if has_stale else 0

        if args.command == "retrieve":
            ret = await retriever.retrieve_context(args.query, domain_code=args.domain)
            print(f"检索结果 [{ret.status}] (mode={ret.retrieval_mode})")
            for warn in ret.warnings:
                print(f"  [提示] {warn}")
            if ret.status == "needs_clarification":
                print("  候选报表模块:")
                for cand in ret.clarification_candidates:
                    hi = ", ".join(cand.matched_highlights)
                    hi_part = f" ({hi})" if hi else ""
                    print(f"    - {cand.domain_code} | {cand.name} [score={cand.score}]{hi_part}")
                return 0
            if ret.domain is None:
                return 0
            print(f"  锁定模块: {ret.domain.code} ({ret.domain.name}) v{ret.release_version}")
            print(
                f"  命中摘要: 指标 {len(ret.metrics)} / 表 {len(ret.tables)} / "
                f"关联边 {len(ret.joins)} / 编码 {len(ret.value_anchors)} / "
                f"规则 {len(ret.rules)} / 黄金案例 {len(ret.verified_queries)} / "
                f"漂移阻断 {len(ret.blocked_assets)}"
            )
            for m in ret.metrics:
                print(f"  [指标] {m.code} ({m.name})")
            for tv in ret.tables:
                wm = tv.watermark_date or "未知"
                print(
                    f"  [表] {tv.table.table_ref} ({tv.table.name}, "
                    f"列数={len(tv.columns)}, 水位线={wm})"
                )
            for anc in ret.value_anchors:
                print(
                    f"  [编码] '{anc.matched_term}' -> "
                    f"{anc.table_ref}.{anc.column_name} = {anc.raw_value!r} ({anc.label})"
                )
            for blk in ret.blocked_assets:
                col_part = f".{blk.column_name}" if blk.column_name else ""
                print(
                    f"  [阻断] {blk.asset_type.value}|{blk.asset_key} "
                    f"({blk.table_ref}{col_part}): {blk.detail}"
                )
            if ret.catalog is not None:
                print(
                    f"  [小模块精简目录] 表 {len(ret.catalog.tables)} 张 / "
                    f"指标 {len(ret.catalog.metrics)} 个"
                )
            return 0

        if args.command == "expand-table":
            exp_res = await retriever.expand_table(args.domain, args.table)
            tv = exp_res.table_view
            wm = tv.watermark_date or "未知"
            print(
                f"展开表 {tv.table.table_ref} ({tv.table.name}, "
                f"{exp_res.domain_code} v{exp_res.release_version}, 水位线={wm})"
            )
            print(
                f"  允许列 {len(tv.columns)} / 编码 {len(exp_res.value_anchors)} / "
                f"绑定规则 {len(exp_res.rules)} / 1跳关联边 {len(exp_res.direct_joins)}"
            )
            for col in tv.columns:
                hint = f" [{col.conversion_hint}]" if col.conversion_hint else ""
                print(f"    - {col.column_name}: {col.name}{hint}")
            return 0

        if args.command == "join-paths":
            jp = await retriever.find_join_paths(
                args.domain,
                args.from_table,
                args.to_table,
                max_hops=args.max_hops,
                max_paths=args.max_paths,
                offset=args.offset,
            )
            print(
                f"候选连表路径 ({jp.from_table} <-> {jp.to_table}, "
                f"返回 {len(jp.paths)} 条, has_more={jp.has_more}):"
            )
            for idx, path in enumerate(jp.paths, start=jp.offset + 1):
                chain = " -> ".join(path.tables)
                print(f"  #{idx} ({path.hops} 跳): {chain}")
                for edge in path.edges:
                    note = f" [{edge.note}]" if edge.note else ""
                    print(
                        f"      {edge.left_table_ref} -> {edge.right_table_ref} "
                        f"({edge.cardinality}){note}"
                    )
            return 0

        if args.command == "datasource-set":
            assert actor is not None
            password = _resolve_datasource_password(args, effective_env)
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

        if args.command == "probe-join":
            probe = await wh_store.probe_join(args.join_key)
            status_tag = "OK" if probe.matches_declared else "CONFLICT"
            print(
                f"关联边测通 [{status_tag}] ({probe.probe_mode}): "
                f"{probe.left_table_ref} -> {probe.right_table_ref} "
                f"[声明={probe.declared_cardinality}]"
            )
            print(f"  结论: {probe.message}")
            for sample in probe.duplicate_samples:
                print(f"  重复键样例: {sample.key_values} (重复 {sample.duplicate_count} 行)")
            return 0 if probe.matches_declared else 1

        if args.command == "smoke":
            smoke = await wh_store.smoke_preview_domain(args.domain)
            base_label = (
                f"v{smoke.compared_against_version}"
                if smoke.compared_against_version is not None
                else "首次发布"
            )
            print(
                f"发布前冒烟预览 ({smoke.domain_code}, 对比基线={base_label}): "
                f"试算/跳过 {len(smoke.items)} 项, 未改动跳过 {smoke.skipped_unchanged_count} 项"
            )
            for smoke_item in smoke.items:
                tag = {"ok": "OK  ", "skipped": "SKIP", "error": "ERR "}[smoke_item.status]
                unit_suffix = f" {smoke_item.unit}" if smoke_item.unit else ""
                if smoke_item.status == "ok":
                    date_info = (
                        f" 分区={smoke_item.partition_date}" if smoke_item.partition_date else ""
                    )
                    print(
                        f"  [{tag}] ({smoke_item.change_type}) {smoke_item.metric_code} = "
                        f"{smoke_item.value}{unit_suffix} "
                        f"(命中 {smoke_item.row_count} 行{date_info})"
                    )
                else:
                    print(
                        f"  [{tag}] ({smoke_item.change_type}) {smoke_item.metric_code}: "
                        f"{smoke_item.message}"
                    )
            return 0

        if args.command == "drift-check":
            patrol = await wh_store.patrol_schema_drift(
                datasource_code=args.datasource,
                table_refs=args.table_refs,
            )
            print(
                f"结构漂移巡检完成: 检查 {patrol.checked_tables} 张表 / "
                f"结构变更 {len(patrol.changed_tables)} / 缺失 {len(patrol.missing_tables)} / "
                f"受影响资产 {len(patrol.opened_issues)} / 自动消解 {patrol.resolved_count}"
            )
            for drift_issue in patrol.opened_issues:
                col_part = f".{drift_issue.column_name}" if drift_issue.column_name else ""
                print(
                    f"  [INCOMPATIBLE] {drift_issue.asset_type.value}|{drift_issue.asset_key} "
                    f"({drift_issue.table_ref}{col_part}): {drift_issue.detail}"
                )
            return 0

        if args.command == "drift-list":
            drift_rows = await wh_store.list_drift_issues(
                domain_code=args.domain,
                include_resolved=args.include_resolved,
            )
            print(f"漂移告警清单: 共 {len(drift_rows)} 条")
            for drift_issue in drift_rows:
                tag = "INCOMPATIBLE" if drift_issue.status == "incompatible" else "RESOLVED"
                col_part = f".{drift_issue.column_name}" if drift_issue.column_name else ""
                print(
                    f"  [{tag}] {drift_issue.asset_type.value}|{drift_issue.asset_key} "
                    f"({drift_issue.table_ref}{col_part}, {drift_issue.drift_kind}): "
                    f"{drift_issue.detail}"
                )
            return 0

        if args.command == "check-sql":
            sql_text = _resolve_sql_text(args)
            g_ctx = await _load_guardrail_context_for_cli(store, wh_store, args)
            guard = SqlGuardrail(GuardrailConfig(max_partition_span_days=args.max_span_days))
            decision = guard.validate_and_rewrite(sql_text, g_ctx, dialect=args.dialect)
            if not decision.passed:
                print(f"SQL 护栏安检 [BLOCKED] (共 {len(decision.violations)} 项违规):")
                for vio in decision.violations:
                    print(f"  [{vio.gate}] ({vio.code}) {vio.message}")
                return 1
            lane_tag = "GREEN(官方认证)" if decision.lane == "green" else "YELLOW(探索计算)"
            print(f"SQL 护栏安检 [PASS] 口径={lane_tag}")
            if decision.yellow_reasons:
                for reason in decision.yellow_reasons:
                    print(f"  [黄标说明] {reason}")
            print(f"  涉及表: {', '.join(decision.referenced_tables)}")
            print(f"  改写后安全 SQL:\n{decision.rewritten_sql}")
            return 0

        if args.command == "run-sql":
            sql_text = _resolve_sql_text(args)
            g_ctx = await _load_guardrail_context_for_cli(store, wh_store, args)
            adapter, default_db = await wh_store.open_adapter(args.datasource)
            g_cfg = GuardrailConfig(max_partition_span_days=args.max_span_days)
            c_cfg = CostCheckConfig(
                max_partitions=(
                    args.max_partitions if args.max_partitions is not None else args.max_span_days
                ),
                max_mysql_full_scan_rows=args.max_mysql_full_scan_rows,
            )
            executor = SafeQueryExecutor(guardrail_config=g_cfg, cost_config=c_cfg)
            exec_res = await executor.execute(
                sql_text,
                g_ctx,
                adapter,
                max_rows=args.max_rows,
                database=default_db,
            )
            if exec_res.status != "ok":
                print(f"安全执行失败 [{exec_res.status.upper()}]: {exec_res.error_message}")
                for vio in exec_res.violations:
                    print(f"  [{vio.gate}] ({vio.code}) {vio.message}")
                if exec_res.schema_drift_suspected:
                    print(
                        "  [疑似表结构漂移] 建议复核涉及表: "
                        f"{', '.join(exec_res.referenced_tables)}"
                    )
                return 1
            lane_tag = "GREEN(官方认证)" if exec_res.lane == "green" else "YELLOW(探索计算)"
            print(f"安全执行成功 [OK] 口径={lane_tag} 返回 {exec_res.row_count} 行")
            for reason in exec_res.yellow_reasons:
                print(f"  [黄标说明] {reason}")
            for notice in exec_res.freshness_notices:
                print(f"  [时效提醒:{notice.kind}] {notice.message}")
            if exec_res.columns:
                header = " | ".join(
                    f"{c.display_name}[{'绿' if c.lane == 'green' else '黄'}]"
                    for c in exec_res.columns
                )
                print(f"  表头: {header}")
            for row_idx, disp in enumerate(exec_res.display_rows[:20], start=1):
                vals = " | ".join(
                    "NULL" if disp.get(c.key) is None else str(disp.get(c.key))
                    for c in exec_res.columns
                )
                print(f"  #{row_idx}: {vals}")
            for sug in exec_res.empty_result_suggestions:
                print(f"  [0行建议] {sug.message}")
            return 0

        raise ValueError(f"未知命令: {args.command}")
    finally:
        if embedder is not None:
            await embedder.aclose()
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
    except (ValueError, OSError, pymysql.MySQLError, SQLAlchemyError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1
