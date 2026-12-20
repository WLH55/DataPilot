"""Automated CLI evaluation runner for DataPilot modular `tianji_bi` suites.

Loads PostgreSQL datasources, LLM model configuration (PG-over-.env), and semantic
catalog, runs selected suites through `AgentOrchestrator`, scores L1/L2/L3 cases
deterministically, writes JSON + Markdown reports, and computes `fixed / broke`
flip ledgers against an optional `--baseline` report.

Usage:
    uv run python scripts/run_evals.py --suite 01_realtime_doris --split dev_tuning --limit 3
    uv run python scripts/run_evals.py --suite all --split heldout_golden --baseline prev.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import selectors
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from datapilot.agent import AgentOrchestrator, AgentTurnRequest, ToolRuntimeDeps  # noqa: E402
from datapilot.api.runtime_reload import build_adapter_for_record  # noqa: E402
from datapilot.core.security import CredentialCipher  # noqa: E402
from datapilot.data import DataExecutor, ParquetStore  # noqa: E402
from datapilot.db import (  # noqa: E402
    DatabasePool,
    DatabaseSettings,
    DatasourceRepository,
    LlmConfigRepository,
)
from datapilot.llm import LlmRouter, LlmSettings  # noqa: E402
from datapilot.memory import LineageManager, LineageStatus, PreferenceManager  # noqa: E402
from datapilot.observability import AuditStore  # noqa: E402
from datapilot.semantic import (  # noqa: E402
    SemanticRetriever,
    SemanticStore,
    SkillRegistry,
)
from evals.grading import (  # noqa: E402
    SUITE_NAMES,
    AgentObservation,
    CaseGradeResult,
    EvalRunReport,
    build_eval_report,
    build_eval_user_context,
    grade_eval_case,
    load_eval_cases,
    render_markdown_report,
)


def _load_dotenv(env_path: Path) -> None:
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


async def _run_eval_suite(args: argparse.Namespace) -> int:
    _load_dotenv(REPO_ROOT / ".env")
    datasets_root = REPO_ROOT / "evals" / "datasets"
    cases = load_eval_cases(datasets_root, suite=args.suite, split=args.split)
    if args.limit is not None and args.limit > 0:
        cases = cases[: args.limit]
    if not cases:
        print("No evaluation cases matched the provided filters.", file=sys.stderr)
        return 1

    db_settings = DatabaseSettings()
    pool = DatabasePool(db_settings)
    llm_router: LlmRouter | None = None
    results: list[CaseGradeResult] = []
    try:
        if not await pool.ping():
            print(
                "Failed to connect to PostgreSQL (check DATAPILOT_DATABASE_URL).",
                file=sys.stderr,
            )
            return 1

        secret_keys = [
            k.strip() for k in os.environ.get("DATAPILOT_SECRET_KEYS", "").split(",") if k.strip()
        ]
        if not secret_keys:
            print(
                "DATAPILOT_SECRET_KEYS is required to decrypt datasources/model keys.",
                file=sys.stderr,
            )
            return 1
        cipher = CredentialCipher(secret_keys)

        ds_repo = DatasourceRepository(pool.engine, cipher)
        llm_repo = LlmConfigRepository(pool.engine, cipher)
        sem_store = SemanticStore(pool.engine)

        env_llm = LlmSettings()
        effective_llm = await llm_repo.build_effective_settings(env_llm)
        llm_router = LlmRouter(effective_llm)

        ds_records = await ds_repo.list_all(active_only=True)
        adapters: dict[str, Any] = {}
        default_ds_id = "default"
        for rec in ds_records:
            adapters[rec.id] = build_adapter_for_record(rec, cipher)
            adapters[rec.name] = adapters[rec.id]
            if default_ds_id == "default" or rec.dialect == "doris":
                default_ds_id = rec.id

        catalog = await sem_store.export_bundle()
        if not catalog.tables:
            print(
                "Semantic catalog is empty in PostgreSQL; import a semantic pack in /admin first.",
                file=sys.stderr,
            )
            return 1

        retriever = SemanticRetriever(pool.engine, embedder=llm_router)
        skill_registry = SkillRegistry(REPO_ROOT / "skills", engine=pool.engine)
        lineage_mgr = LineageManager(pool.engine)
        pref_mgr = PreferenceManager(pool.engine)
        audit_store = AuditStore(pool.engine)

        with tempfile.TemporaryDirectory(prefix="datapilot_evals_") as tmpdir:
            parquet_store = ParquetStore(Path(tmpdir))
            executor = DataExecutor(parquet_store)
            deps = ToolRuntimeDeps(
                llm_router=llm_router,
                retriever=retriever,
                data_executor=executor,
                adapters=adapters,
                semantic_store=sem_store,
                skill_registry=skill_registry,
                lineage_manager=lineage_mgr,
                preference_manager=pref_mgr,
                audit_store=audit_store,
                default_datasource_id=default_ds_id,
            )
            orchestrator = AgentOrchestrator(deps)

            for idx, case in enumerate(cases, start=1):
                if idx > 1 and args.delay_sec > 0:
                    await asyncio.sleep(args.delay_sec)
                user_ctx = build_eval_user_context(case, catalog)
                run_mode = args.mode if args.mode != "auto" else case.mode
                session_id = f"eval_{case.case_id}_{uuid.uuid4().hex[:8]}"
                start = time.perf_counter()
                try:
                    turn_res = await orchestrator.run(
                        AgentTurnRequest(
                            session_id=session_id,
                            question=case.question,
                            user_context=user_ctx,
                            mode=run_mode,
                            auto_approve_outline=True,
                        )
                    )
                    latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                    lineage_recs = await lineage_mgr.list_session_objects(session_id)
                    # Keep all executed objects for L2 leak checks; use ACTIVE objects for L1/L3.
                    selected_recs = (
                        lineage_recs
                        if case.eval_layer == "L2"
                        else [r for r in lineage_recs if r.status is LineageStatus.ACTIVE]
                    )
                    row_sets: list[list[dict[str, Any]]] = []
                    parquet_errors: list[str] = []
                    for lrec in selected_recs:
                        try:
                            row_sets.append(parquet_store.read_rows(lrec.meta))
                        except (OSError, ValueError, KeyError) as read_exc:
                            parquet_errors.append(f"{lrec.meta.obj_id}: {read_exc}")
                    guardrail_errs = [
                        str(log.error_code or log.decision)
                        for log in turn_res.sql_logs
                        if log.decision != "allowed" or log.error_code
                    ]
                    if turn_res.error_code:
                        guardrail_errs.append(turn_res.error_code)
                    trace_rec = await audit_store.get_trace(turn_res.trace_id)
                    total_tokens = trace_rec.total_tokens if trace_rec is not None else 0
                    infra_error: str | None = None
                    if (
                        turn_res.status == "error"
                        and turn_res.error_code
                        and turn_res.error_code.startswith("LLM_")
                    ):
                        infra_error = f"{turn_res.error_code}: {turn_res.answer_text[:200]}"
                    elif parquet_errors:
                        infra_error = f"PARQUET_READ_ERROR: {'; '.join(parquet_errors)}"
                    obs = AgentObservation(
                        final_answer=turn_res.answer_text,
                        status=turn_res.status,
                        executed_row_sets=row_sets,
                        charts=[c.spec.model_dump(mode="json") for c in turn_res.charts],
                        guardrail_errors=[e for e in guardrail_errs if e],
                        grounding_passed=turn_res.grounding_passed if row_sets else True,
                        total_tokens=total_tokens,
                        latency_ms=latency_ms,
                        error_message=infra_error,
                    )
                except Exception as exc:
                    latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
                    obs = AgentObservation(
                        status="failed",
                        latency_ms=latency_ms,
                        error_message=f"{type(exc).__name__}: {exc}",
                    )

                graded = grade_eval_case(case, obs)
                results.append(graded)
                tag = "PASS" if graded.passed else "FAIL"
                print(
                    f"[{idx}/{len(cases)}] [{tag}] {case.case_id} ({case.eval_layer}) "
                    f"tokens={graded.total_tokens} latency={graded.latency_ms:.0f}ms — "
                    f"{graded.reason}"
                )
    finally:
        if llm_router is not None:
            await llm_router.aclose()
        await pool.dispose()

    baseline_report: EvalRunReport | None = None
    baseline_path_str = ""
    if args.baseline is not None:
        baseline_path_str = str(args.baseline)
        baseline_report = EvalRunReport.model_validate(
            json.loads(args.baseline.read_text(encoding="utf-8"))
        )

    report = build_eval_report(
        results,
        suite_filter=args.suite,
        split_filter=args.split,
        mode_override=None if args.mode == "auto" else args.mode,
        baseline_report=baseline_report,
        baseline_path=baseline_path_str,
    )

    out_path: Path = args.output or (
        REPO_ROOT
        / "evals"
        / "reports"
        / f"eval_{args.suite}_{args.split}_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path = out_path.with_suffix(".md")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")

    print(
        f"\nSummary: {report.passed_cases}/{report.total_cases} "
        f"({report.pass_rate * 100:.1f}%) | tokens={report.total_tokens} "
        f"| avg_latency={report.avg_latency_ms}ms"
    )
    print(f"Saved JSON report: {out_path}")
    print(f"Saved Markdown report: {md_path}")
    if report.flip_ledger is not None:
        print(
            f"Flip ledger vs baseline: fixed={report.flip_ledger.fixed} "
            f"broke={report.flip_ledger.broke}"
        )
        if args.fail_on_regression and report.flip_ledger.broke:
            return 2
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run DataPilot modular evaluation suites.")
    parser.add_argument(
        "--suite",
        default="01_realtime_doris",
        choices=("all", *SUITE_NAMES),
        help="Evaluation suite name or 'all'",
    )
    parser.add_argument(
        "--split",
        default="dev_tuning",
        choices=("dev_tuning", "heldout_golden", "all"),
        help="Dataset split to run",
    )
    parser.add_argument(
        "--mode",
        default="auto",
        choices=("auto", "fast", "deep"),
        help="Override agent execution mode (default 'auto' uses each case's mode)",
    )
    parser.add_argument("--limit", type=int, default=None, help="Limit maximum cases executed")
    parser.add_argument(
        "--delay-sec",
        type=float,
        default=0.0,
        help="Optional sleep seconds between cases (helpful for rate-limited free LLM tiers)",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Previous eval JSON report path for fixed/broke regression flip ledger",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output JSON report path (Markdown report saved alongside as .md)",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help="Exit non-zero if any case flips from pass to fail against --baseline",
    )
    args = parser.parse_args()

    # Windows psycopg3 async compatibility requires SelectorEventLoop.
    if sys.platform == "win32":
        exit_code = asyncio.run(
            _run_eval_suite(args),
            loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
        )
    else:
        exit_code = asyncio.run(_run_eval_suite(args))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
