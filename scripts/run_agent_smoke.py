"""Optional local CLI smoke runner for interactive Fast/Deep DataPilot agent verification.

Reads PostgreSQL 17, warehouse (Doris/MySQL), and OpenAI-compatible LLM settings strictly
from environment variables (or an explicitly passed --env-file). Contains ZERO hardcoded
secrets, API keys, or LAN IP addresses.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from cryptography.fernet import Fernet

from datapilot.agent import (
    AgentEvent,
    AgentEventType,
    AgentOrchestrator,
    AgentTurnRequest,
    AskUserDecision,
    OutlineDecision,
    RequestedMode,
    ToolRuntimeDeps,
)
from datapilot.core.errors import FailClosedError
from datapilot.core.security import CredentialCipher, TableGrant, UserContext
from datapilot.data import (
    DataExecutor,
    DorisAdapter,
    MySQLAdapter,
    ParquetStore,
    WarehouseAdapter,
    WarehouseConnectionConfig,
)
from datapilot.db import (
    DatabasePool,
    DatabaseSettings,
    PostgresCheckpointerManager,
    ensure_compatible_event_loop_policy,
)
from datapilot.llm import LlmRouter, LlmSettings, ModelRole
from datapilot.memory import LineageManager, PreferenceManager
from datapilot.observability import AuditStore, PostgresSpanExporter, setup_telemetry
from datapilot.semantic import SemanticDrafter, SemanticRetriever, SemanticStore, SkillRegistry

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = _REPO_ROOT / "skills"


@dataclass(frozen=True, slots=True)
class SmokeCliOptions:
    question: str
    mode: RequestedMode
    session_id: str
    auto_approve_outline: bool
    draft_from_warehouse: bool
    user_id: str
    dept_id: str
    parquet_dir: Path
    env_file: Path | None


def _parse_args(argv: Sequence[str] | None = None) -> SmokeCliOptions:
    parser = argparse.ArgumentParser(
        description="Run a live DataPilot AgentOrchestrator turn against local PG 17 + warehouses."
    )
    parser.add_argument("--question", required=True, help="Analytical question to run.")
    parser.add_argument(
        "--mode",
        choices=("fast", "deep", "auto"),
        default="auto",
        help="Execution mode (default: auto).",
    )
    parser.add_argument(
        "--session-id",
        default=f"smoke-{uuid.uuid4().hex[:8]}",
        help="Session / LangGraph thread_id persisted in PG 17 checkpoints.",
    )
    parser.add_argument(
        "--auto-approve-outline",
        action="store_true",
        help="Automatically approve Deep analysis outline without interactive confirmation.",
    )
    parser.add_argument(
        "--draft-from-warehouse",
        action="store_true",
        help="Draft metadata from configured Doris/MySQL warehouses into PG 17 before running.",
    )
    parser.add_argument(
        "--user-id",
        default=os.environ.get("DATAPILOT_SMOKE_USER_ID", "smoke-analyst"),
        help="User ID for UserContext and preference/audit attribution.",
    )
    parser.add_argument(
        "--dept-id",
        default=os.environ.get("DATAPILOT_SMOKE_DEPT_ID", "smoke-dept"),
        help="Department ID for UserContext and preference/audit attribution.",
    )
    parser.add_argument(
        "--parquet-dir",
        default=os.environ.get("DATAPILOT_PARQUET_DIR", ".datapilot_smoke_parquet"),
        help="Directory for temporary Zstd Parquet DataObjects.",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional local .env file path (never overrides already-exported env vars).",
    )
    ns = parser.parse_args(list(argv) if argv is not None else None)
    return SmokeCliOptions(
        question=str(ns.question),
        mode=cast(RequestedMode, ns.mode),
        session_id=str(ns.session_id),
        auto_approve_outline=bool(ns.auto_approve_outline),
        draft_from_warehouse=bool(ns.draft_from_warehouse),
        user_id=str(ns.user_id),
        dept_id=str(ns.dept_id),
        parquet_dir=Path(str(ns.parquet_dir)),
        env_file=Path(str(ns.env_file)) if ns.env_file else None,
    )


def _strip_matching_quotes(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1]
    return cleaned


def _load_env_file_defaults(env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is not None and env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            merged[key.strip()] = _strip_matching_quotes(val)
    merged.update(os.environ)
    return merged


def _first_env(env: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        val = env.get(key)
        if val is not None and val.strip():
            return val.strip()
    return None


def _first_present_env(env: Mapping[str, str], *keys: str) -> str | None:
    for key in keys:
        if key in env:
            return env[key]
    return None


def _build_warehouse_adapters(
    env: Mapping[str, str],
    cipher: CredentialCipher,
) -> dict[str, WarehouseAdapter]:
    adapters: dict[str, WarehouseAdapter] = {}

    doris_host = _first_env(env, "DATAPILOT_DORIS_HOST", "TEST_DORIS_HOST")
    doris_db = _first_env(env, "DATAPILOT_DORIS_DB", "TEST_DORIS_DB")
    if doris_host and doris_db:
        doris_port = int(_first_env(env, "DATAPILOT_DORIS_PORT", "TEST_DORIS_PORT") or "9030")
        doris_user = _first_env(env, "DATAPILOT_DORIS_USER", "TEST_DORIS_USER") or "root"
        doris_raw_pw = _first_present_env(env, "DATAPILOT_DORIS_PASSWORD", "TEST_DORIS_PASSWORD")
        doris_password = doris_raw_pw if doris_raw_pw is not None else ""
        doris_cfg = WarehouseConnectionConfig(
            host=doris_host,
            port=doris_port,
            user=doris_user,
            encrypted_password=cipher.encrypt(doris_password),
            database=doris_db,
            query_timeout_sec=20,
        )
        adapters["doris"] = DorisAdapter(doris_cfg, cipher)

    mysql_host = _first_env(env, "DATAPILOT_MYSQL_HOST", "TEST_MYSQL_HOST")
    mysql_db = _first_env(env, "DATAPILOT_MYSQL_DB", "TEST_MYSQL_DB")
    mysql_password = _first_present_env(env, "DATAPILOT_MYSQL_PASSWORD", "TEST_MYSQL_PASSWORD")
    if mysql_host and mysql_db and mysql_password is not None:
        mysql_port = int(_first_env(env, "DATAPILOT_MYSQL_PORT", "TEST_MYSQL_PORT") or "3306")
        mysql_user = _first_env(env, "DATAPILOT_MYSQL_USER", "TEST_MYSQL_USER") or "root"
        mysql_cfg = WarehouseConnectionConfig(
            host=mysql_host,
            port=mysql_port,
            user=mysql_user,
            encrypted_password=cipher.encrypt(mysql_password),
            database=mysql_db,
            query_timeout_sec=15,
        )
        adapters["mysql"] = MySQLAdapter(mysql_cfg, cipher)

    return adapters


async def _build_user_context_from_catalog(
    store: SemanticStore,
    *,
    user_id: str,
    dept_id: str,
) -> UserContext:
    bundle = await store.export_bundle()
    table_grants: dict[str, TableGrant] = {}
    for tbl in bundle.tables:
        allowed = frozenset(
            col.column_name for col in tbl.columns if not col.is_pii and not col.is_forbidden
        )
        pii = frozenset(col.column_name for col in tbl.columns if col.is_pii)
        if allowed:
            table_grants[tbl.table_fqn] = TableGrant(
                allowed_columns=allowed,
                pii_columns=pii,
            )
    return UserContext(
        user_id=user_id,
        dept_id=dept_id,
        roles=frozenset({"analyst"}),
        table_grants=table_grants,
    )


def _print_event(event: AgentEvent) -> None:
    et = event.event_type
    payload = event.payload
    if et is AgentEventType.MODE_SELECTED:
        print(
            f"[mode] resolved={payload.get('resolved_mode')} "
            f"reason={payload.get('reason')} max_steps={payload.get('max_steps')}"
        )
    elif et is AgentEventType.ANSWERABLE_CHECKED:
        print(
            f"[answerable] ok={payload.get('answerable')} "
            f"coverage={payload.get('coverage')} missing={payload.get('missing_entities')}"
        )
    elif et is AgentEventType.STEP_STARTED:
        print(f"[step {payload.get('step')}/{payload.get('max_steps')}] mode={payload.get('mode')}")
    elif et is AgentEventType.TOOL_CALLED:
        err = f" error={payload.get('error_code')}" if payload.get("error_code") else ""
        print(f"[tool] {payload.get('tool_name')} ok={payload.get('ok')}{err}")
    elif et is AgentEventType.SQL_EXECUTED:
        print(
            f"[sql] engine={payload.get('engine')} decision={payload.get('decision')} "
            f"rls={payload.get('rls_applied')} obj_id={payload.get('obj_id')} "
            f"rows={payload.get('row_count')}"
        )
        print(f"  raw_sql     : {payload.get('raw_sql')}")
        if payload.get("executed_sql"):
            print(f"  executed_sql: {payload.get('executed_sql')}")
        if payload.get("error_code"):
            print(f"  error_code  : {payload.get('error_code')}")
    elif et is AgentEventType.CHART_BLOCK:
        spec = payload.get("spec") or {}
        print(
            f"[chart] type={spec.get('chart_type')} title={spec.get('title')!r} "
            f"obj_id={spec.get('obj_id')} eligible={payload.get('eligible_chart_types')}"
        )
    elif et is AgentEventType.COMPACTION_APPLIED:
        print(
            f"[compaction] tier={payload.get('tier')} "
            f"masked={payload.get('masked_message_count')} "
            f"summarized={payload.get('summarized_message_count')}"
        )
    elif et is AgentEventType.OUTLINE_INTERRUPT:
        print("\n=== Deep Analysis Outline (Awaiting Confirmation) ===")
        print(json.dumps(payload.get("outline") or {}, ensure_ascii=False, indent=2))
    elif et is AgentEventType.ASK_USER_INTERRUPT:
        print("\n=== Clarification Requested ===")
        print(f"Question: {payload.get('question')}")
        options = payload.get("options") or []
        if options:
            print(f"Options : {', '.join(str(opt) for opt in options)}")
        if payload.get("reason"):
            print(f"Reason  : {payload.get('reason')}")
    elif et is AgentEventType.VERIFICATION_STATUS:
        print(
            f"[verify] grounding_passed={payload.get('grounding_passed')} "
            f"fallback={payload.get('used_deterministic_fallback')} "
            f"judge_status={payload.get('judge_status')}"
        )
    elif et is AgentEventType.FINAL_REPORT:
        print(f"\n=== Final Report (status={payload.get('status')}) ===")
        print(str(payload.get("answer_text") or ""))
    elif et is AgentEventType.ERROR:
        print(
            f"[error] code={payload.get('error_code')} message={payload.get('message')}",
            file=sys.stderr,
        )


def _prompt_outline_decision() -> OutlineDecision:
    while True:
        try:
            raw = input("Outline decision [approve / revise / cancel]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return OutlineDecision(action="cancel")
        if raw in ("approve", "a", "yes", "y", ""):
            return OutlineDecision(action="approve")
        if raw in ("cancel", "c", "no", "n"):
            return OutlineDecision(action="cancel")
        if raw in ("revise", "r"):
            try:
                feedback = input("Revision feedback: ").strip()
            except (EOFError, KeyboardInterrupt):
                return OutlineDecision(action="cancel")
            return OutlineDecision(action="revise", feedback=feedback)
        print("Please enter 'approve', 'revise', or 'cancel'.")


def _prompt_ask_user_decision() -> AskUserDecision:
    try:
        answer = input("Your answer (or type 'cancel' to abort): ").strip()
    except (EOFError, KeyboardInterrupt):
        return AskUserDecision(cancelled=True)
    if not answer or answer.lower() == "cancel":
        return AskUserDecision(cancelled=True)
    return AskUserDecision(answer=answer, cancelled=False)


def _apply_env_defaults(env: Mapping[str, str]) -> None:
    for key, value in env.items():
        os.environ.setdefault(key, value)


async def _run_smoke(options: SmokeCliOptions) -> int:
    env = _load_env_file_defaults(options.env_file)
    _apply_env_defaults(env)

    llm_settings = LlmSettings()
    try:
        llm_settings.resolve_role(ModelRole.REASONING)
    except FailClosedError as exc:
        print(
            f"LLM configuration incomplete ({exc.code}): {exc.message}\n"
            "Export DATAPILOT_LLM_BASE_URL, DATAPILOT_LLM_API_KEY, and DATAPILOT_LLM_MODEL "
            "(or role-specific DATAPILOT_LLM_REASONING_* env vars) before running.",
            file=sys.stderr,
        )
        return 2

    db_settings = DatabaseSettings()
    pool = DatabasePool(db_settings)
    if not await pool.ping():
        print("Unable to connect to PostgreSQL 17. Check DATAPILOT_DATABASE_URL.", file=sys.stderr)
        await pool.dispose()
        return 2

    cipher = CredentialCipher([Fernet.generate_key()])
    adapters = _build_warehouse_adapters(env, cipher)
    llm_router = LlmRouter(llm_settings)
    telemetry = setup_telemetry("datapilot-agent-smoke", exporter=PostgresSpanExporter())

    try:
        store = SemanticStore(pool.engine)
        if options.draft_from_warehouse:
            if not adapters:
                print(
                    "No warehouse adapters configured; set DATAPILOT_DORIS_* / TEST_DORIS_* "
                    "or DATAPILOT_MYSQL_* / TEST_MYSQL_* environment variables.",
                    file=sys.stderr,
                )
                return 2
            for ds_id, adapter in adapters.items():
                draft = await SemanticDrafter(adapter, datasource_id=ds_id).draft_tables()
                counts = await store.upsert_draft_result(draft)
                print(f"[draft] datasource={ds_id} upserted={counts}")

        user_context = await _build_user_context_from_catalog(
            store, user_id=options.user_id, dept_id=options.dept_id
        )
        default_ds = "doris" if "doris" in adapters else next(iter(adapters), "default")
        deps = ToolRuntimeDeps(
            llm_router=llm_router,
            retriever=SemanticRetriever(pool.engine, embedder=llm_router),
            data_executor=DataExecutor(ParquetStore(options.parquet_dir)),
            adapters=adapters,
            semantic_store=store,
            skill_registry=SkillRegistry(_SKILLS_ROOT, engine=pool.engine),
            lineage_manager=LineageManager(pool.engine),
            preference_manager=PreferenceManager(pool.engine),
            audit_store=AuditStore(pool.engine),
            default_datasource_id=default_ds,
        )

        async with PostgresCheckpointerManager(db_settings) as ckpt_mgr:
            orch = AgentOrchestrator(deps, checkpointer=ckpt_mgr.saver, tracer=telemetry.tracer)
            request = AgentTurnRequest(
                session_id=options.session_id,
                question=options.question,
                user_context=user_context,
                mode=options.mode,
                auto_approve_outline=options.auto_approve_outline,
            )

            pending_interrupt: Literal["outline", "ask_user"] | None = None
            async for event in orch.run_stream(request):
                _print_event(event)
                if event.event_type is AgentEventType.OUTLINE_INTERRUPT:
                    pending_interrupt = "outline"
                elif event.event_type is AgentEventType.ASK_USER_INTERRUPT:
                    pending_interrupt = "ask_user"
                elif event.event_type is AgentEventType.FINAL_REPORT:
                    pending_interrupt = None

            while pending_interrupt is not None:
                decision: OutlineDecision | AskUserDecision = (
                    _prompt_outline_decision()
                    if pending_interrupt == "outline"
                    else _prompt_ask_user_decision()
                )
                next_interrupt: Literal["outline", "ask_user"] | None = None
                async for event in orch.resume_stream(
                    session_id=options.session_id,
                    resume_payload=decision,
                ):
                    _print_event(event)
                    if event.event_type is AgentEventType.OUTLINE_INTERRUPT:
                        next_interrupt = "outline"
                    elif event.event_type is AgentEventType.ASK_USER_INTERRUPT:
                        next_interrupt = "ask_user"
                    elif event.event_type is AgentEventType.FINAL_REPORT:
                        next_interrupt = None
                pending_interrupt = next_interrupt
    finally:
        telemetry.shutdown()
        await llm_router.aclose()
        await pool.dispose()

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint configuring SelectorEventLoop on Windows before running async smoke turn."""
    ensure_compatible_event_loop_policy()
    options = _parse_args(argv)
    return asyncio.run(_run_smoke(options))


if __name__ == "__main__":
    raise SystemExit(main())
