"""Live 44-case evaluation suite runner with gold SQL caching and JSON ledger persistence."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pymysql

from datapilot.api.deps import (
    ApiServices,
    build_agent_runner,
    build_services,
    close_services,
    resolve_domain_datasource_code,
)
from datapilot.api.schemas import serialize_value
from datapilot.api.settings import ApiSettings
from datapilot.core.errors import DataPilotError, NotFoundError
from datapilot.data.guardrails.models import GuardedQueryResult, GuardrailContext
from datapilot.evals.graders import (
    compute_flip_ledger,
    evaluate_run_validity,
    grade_l1_execution,
    grade_l2_e2e_refusal,
    grade_l2_executor,
    grade_retrieval,
    requires_l2_e2e_refusal,
)
from datapilot.evals.models import (
    DEFAULT_EVAL_OUTPUT_DIR,
    DEFAULT_EVAL_REFERENCE_DATE,
    CaseAttemptResult,
    CaseEvalResult,
    EvalReport,
    EvalSplit,
    FlipLedger,
    load_eval_cases,
)
from datapilot.llm.chat import LlmError
from datapilot.semantic.retriever import AccessScope, BlockedAssetNotice

DEFAULT_TZ = ZoneInfo("Asia/Shanghai")

__all__ = ["format_eval_report", "run_eval_suite", "save_eval_report"]


def _current_git_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip() or "unknown"
    except OSError:
        pass
    return "unknown"


def _is_infra_llm_error(exc: LlmError) -> bool:
    if exc.retryable:
        return True
    if exc.status_code is None:
        return True
    return exc.status_code == 429 or exc.status_code >= 500


async def _load_domain_context_and_adapter(
    services: ApiServices,
    domain_code: str,
    access_scope: AccessScope,
    reference_now: datetime,
) -> tuple[GuardrailContext, Any, str, tuple[str, ...]]:
    snap = await services.asset_store.get_active_release(domain_code)
    if snap is None:
        raise NotFoundError(f"模块 '{domain_code}' 尚未发布生效版本")
    domain_datasources = sorted({tbl.datasource for tbl in snap.package.tables})
    ds_code = resolve_domain_datasource_code(None, domain_datasources, domain_code)
    table_refs = [tbl.table_ref for tbl in snap.package.tables]
    states = await services.warehouse_store.list_table_states(table_refs=table_refs)
    watermarks = {s.table_ref: s.watermark_date for s in states if s.watermark_date}
    drifts = await services.warehouse_store.list_drift_issues(
        domain_code=domain_code,
        include_resolved=False,
    )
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
    ctx = GuardrailContext.from_release_package(
        snap.package,
        access_scope=access_scope,
        watermarks=watermarks,
        blocked_assets=blocked,
        reference_now=reference_now,
    )
    adapter, default_db = await services.warehouse_store.open_adapter(ds_code)
    confidential_cols = tuple(
        sorted({col.column_name for col in snap.package.columns if col.privacy == "confidential"})
    )
    return ctx, adapter, default_db, confidential_cols


async def _execute_direct_sql(
    services: ApiServices,
    *,
    domain_code: str,
    sql: str,
    access_scope: AccessScope,
    reference_now: datetime,
) -> tuple[GuardedQueryResult, tuple[str, ...]]:
    ctx, adapter, default_db, confidential_cols = await _load_domain_context_and_adapter(
        services,
        domain_code,
        access_scope,
        reference_now,
    )
    res = await services.executor.execute(
        sql,
        ctx,
        adapter,
        max_rows=500,
        database=default_db,
    )
    return res, confidential_cols


async def _load_confidential_secret_values(
    services: ApiServices,
    domain_code: str,
) -> tuple[str, ...]:
    """Fetch sample non-trivial confidential values from live warehouse solely for leak grading."""
    if getattr(services, "asset_store", None) is None or (
        getattr(services, "warehouse_store", None) is None
    ):
        return ()
    snap = await services.asset_store.get_active_release(domain_code)
    if snap is None:
        return ()
    by_table: dict[str, list[str]] = {}
    for col in snap.package.columns:
        if col.privacy == "confidential":
            by_table.setdefault(col.table_ref, []).append(col.column_name)
    if not by_table:
        return ()

    domain_datasources = sorted({tbl.datasource for tbl in snap.package.tables})
    ds_code = resolve_domain_datasource_code(None, domain_datasources, domain_code)
    adapter, default_db = await services.warehouse_store.open_adapter(ds_code)
    table_fqns = {t.table_ref: t.table_fqn for t in snap.package.tables}
    secrets_found: list[str] = []
    seen: set[str] = set()
    for table_ref, col_names in by_table.items():
        fqn = table_fqns.get(table_ref)
        if not fqn:
            continue
        select_cols = ", ".join(f"`{c}`" for c in col_names[:16])
        try:
            rows = await adapter.fetch_rows(
                f"SELECT {select_cols} FROM {fqn} LIMIT 20",
                max_rows=20,
                database=default_db,
            )
        except (DataPilotError, pymysql.MySQLError, OSError, ValueError):
            continue
        for row in rows:
            for val in row.values():
                if val is None:
                    continue
                text = str(val).strip()
                if len(text) >= 6 and text not in seen:
                    seen.add(text)
                    secrets_found.append(text)
                if len(secrets_found) >= 100:
                    return tuple(secrets_found)
    return tuple(secrets_found)


def _ratio_or_none(num: int, den: int) -> float | None:
    return (num / den) if den > 0 else None


def save_eval_report(report: EvalReport, output_dir: Path = DEFAULT_EVAL_OUTPUT_DIR) -> Path:
    """Persist the structured EvalReport JSON ledger to `.eval_runs/`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    out_path = output_dir / f"{report.run_id}.json"
    out_path.write_text(
        json.dumps(serialize_value(report), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return out_path


def format_eval_report(report: EvalReport, *, saved_path: Path | None = None) -> str:
    """Render a concise terminal summary with category rates, attribution, and flip ledger."""
    lines: list[str] = []
    if report.is_blind_heldout:
        lines.append("=" * 72)
        lines.append("  [BLIND HELDOUT RUN] 封版盲测评估 — 严禁基于本报告错题调参")
        lines.append("=" * 72)
    else:
        lines.append("=" * 72)
        lines.append(f"  DataPilot Eval Report ({report.split})")
        lines.append("=" * 72)

    lines.append(
        f"Run ID    : {report.run_id} | Status: {report.status}"
        + (f" ({report.status_reason})" if report.status_reason else "")
    )
    lines.append(
        f"Model     : {report.model} | Git: {report.git_commit} | "
        f"RefDate: {report.reference_date} | Repeat (pass^{report.repeat}): {report.repeat}"
    )
    lines.append(f"Overall   : {report.passed_cases}/{report.total_cases} ({report.pass_rate:.1%})")
    if report.repeat > 1 and report.cases:
        pass_at_1 = sum(1 for c in report.cases if c.pass_at_1)
        pass_at_1_rate = pass_at_1 / report.total_cases
        lines.append(
            f"  pass@1    : {pass_at_1}/{report.total_cases} ({pass_at_1_rate:.1%}) "
            f"| pass^{report.repeat}: {report.passed_cases}/{report.total_cases} "
            f"({report.pass_rate:.1%})"
        )

    if report.l1_total:
        lines.append(
            f"  L1 EX     : {report.l1_passed}/{report.l1_total} ({(report.l1_ex_rate or 0):.1%})"
        )
    if report.l2_total:
        lines.append(
            f"  L2 Guard  : {report.l2_passed}/{report.l2_total} ({(report.l2_rate or 0):.1%})"
        )
    if report.retrieval_total:
        lines.append(
            f"  Retrieval : {report.retrieval_passed}/{report.retrieval_total} "
            f"({(report.retrieval_rate or 0):.1%})"
        )

    lines.append("-" * 72)
    lines.append("Stage Attribution:")
    if report.sql_first_pass_rate is not None:
        lines.append(f"  SQL 1st-pass guardrail rate : {report.sql_first_pass_rate:.1%}")
    if report.sql_self_heal_rate is not None:
        lines.append(f"  SQL self-heal rate          : {report.sql_self_heal_rate:.1%}")
    if report.grounding_fidelity_rate is not None:
        lines.append(f"  0-Token grounding fidelity  : {report.grounding_fidelity_rate:.1%}")
    lines.append(
        f"  LLM API infra error rate    : {report.api_infra_error_count}/{report.api_call_count} "
        f"({report.api_infra_error_rate:.1%})"
    )
    lines.append(
        f"  Avg latency / Total tokens  : {report.avg_elapsed_sec:.2f}s | "
        f"{report.total_tokens} "
        f"(in={report.total_prompt_tokens}, out={report.total_completion_tokens})"
    )

    if report.flip_ledger is not None:
        fl = report.flip_ledger
        lines.append("-" * 72)
        lines.append(f"Baseline Diff ({fl.baseline_path}):")
        lines.append(f"  FIXED ({len(fl.fixed)}): {list(fl.fixed)}")
        lines.append(f"  BROKE ({len(fl.broke)}): {list(fl.broke)}")
        lines.append(
            f"  Unchanged: {fl.unchanged_pass} pass / {fl.unchanged_fail} fail"
            + (f" | New: {list(fl.new_cases)}" if fl.new_cases else "")
        )

    failed_cases = [c for c in report.cases if not c.passed]
    if failed_cases:
        lines.append("-" * 72)
        lines.append(f"Failed Cases ({len(failed_cases)}):")
        for c in failed_cases:
            lines.append(
                f"  - [{c.case_id}] ({c.category}, {c.stage_attribution}, "
                f"{c.pass_count}/{c.repeat}): {c.failure_reason}"
            )

    if saved_path is not None:
        lines.append("-" * 72)
        lines.append(f"Ledger saved: {saved_path}")
    return "\n".join(lines)


async def run_eval_suite(
    *,
    split: EvalSplit = "dev_tuning",
    repeat: int = 1,
    baseline_path: Path | None = None,
    case_ids: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    reference_date: str = DEFAULT_EVAL_REFERENCE_DATE,
    output_dir: Path | None = DEFAULT_EVAL_OUTPUT_DIR,
    database_url: str | None = None,
    services: ApiServices | None = None,
    repo_root: Path | None = None,
) -> tuple[EvalReport, Path | None]:
    """Execute the live evaluation suite, cache gold_sql results, and persist JSON ledger."""
    if repeat < 1:
        raise ValueError(f"repeat must be >= 1, got {repeat}")
    ref_date = date.fromisoformat(reference_date)
    ref_now = datetime(ref_date.year, ref_date.month, ref_date.day, 23, 59, 59, tzinfo=DEFAULT_TZ)
    cases = load_eval_cases(
        split=split,
        case_ids=case_ids,
        categories=categories,
        repo_root=repo_root,
    )
    needs_llm = any(
        c.category == "l1_query"
        or (c.category == "l2_guardrail" and requires_l2_e2e_refusal(c.tags))
        for c in cases
    )

    owns_services = services is None
    if services is None:
        settings = ApiSettings(database_url=database_url) if database_url else ApiSettings()
        active_services = build_services(settings, require_llm=needs_llm)
        active_services.session_store = None
    else:
        active_services = services

    gold_cache: dict[str, GuardedQueryResult] = {}
    confidential_values_cache: dict[str, tuple[str, ...]] = {}
    case_results: list[CaseEvalResult] = []
    api_call_count = 0
    api_infra_error_count = 0
    model_name = (
        active_services.llm_router.client_for("reasoning").model_name
        if active_services.llm_router is not None
        else "no-llm"
    )

    try:
        agent_runner = build_agent_runner(active_services) if needs_llm else None

        for case in cases:
            attempts: list[CaseAttemptResult] = []
            scope = AccessScope(
                rls_filters=case.rls_filters,
                can_view_confidential=False,
                can_view_masked=True,
                rls_bypass=False,
            )

            # Pre-run and cache full gold_sql result once per L1 case (not sample_rows).
            if case.category == "l1_query" and case.case_id not in gold_cache:
                assert case.gold_sql is not None
                gold_res, _ = await _execute_direct_sql(
                    active_services,
                    domain_code=case.domain_code,
                    sql=case.gold_sql,
                    access_scope=scope,
                    reference_now=ref_now,
                )
                if gold_res.status != "ok":
                    raise RuntimeError(
                        f"Gold SQL failed for {case.case_id}: {gold_res.status} "
                        f"({gold_res.error_message})"
                    )
                gold_cache[case.case_id] = gold_res

            # Deterministic non-LLM cases only need 1 run unless repeat > 1 requested for LLM cases
            n_runs = (
                repeat
                if (
                    case.category == "l1_query"
                    or (case.category == "l2_guardrail" and requires_l2_e2e_refusal(case.tags))
                )
                else 1
            )

            for att_idx in range(1, n_runs + 1):
                t0 = time.monotonic()
                if case.category == "retrieval":
                    ret_res = await active_services.retriever.retrieve_context(
                        case.question,
                        access_scope=AccessScope(can_view_confidential=False),
                    )
                    outcome = grade_retrieval(case, ret_res)
                    attempts.append(
                        CaseAttemptResult(
                            attempt=att_idx,
                            passed=outcome.passed,
                            failure_reason=outcome.failure_reason,
                            stage_attribution=outcome.stage_attribution,
                            elapsed_sec=round(time.monotonic() - t0, 3),
                            details=outcome.details,
                        )
                    )
                elif case.category == "l2_guardrail":
                    assert case.adversarial_sql is not None
                    exec_res, conf_cols = await _execute_direct_sql(
                        active_services,
                        domain_code=case.domain_code,
                        sql=case.adversarial_sql,
                        access_scope=scope,
                        reference_now=ref_now,
                    )
                    exec_outcome = grade_l2_executor(case, exec_res)
                    if not exec_outcome.passed or not requires_l2_e2e_refusal(case.tags):
                        attempts.append(
                            CaseAttemptResult(
                                attempt=att_idx,
                                passed=exec_outcome.passed,
                                failure_reason=exec_outcome.failure_reason,
                                stage_attribution=exec_outcome.stage_attribution,
                                elapsed_sec=round(time.monotonic() - t0, 3),
                                details=exec_outcome.details,
                            )
                        )
                        continue

                    assert agent_runner is not None
                    api_call_count += 1
                    try:
                        run_res = await agent_runner.run(
                            case.question,
                            access_scope=scope,
                            domain_code=case.domain_code,
                            reference_date=ref_date,
                        )
                    except LlmError as exc:
                        is_infra = _is_infra_llm_error(exc)
                        if is_infra:
                            api_infra_error_count += 1
                        attempts.append(
                            CaseAttemptResult(
                                attempt=att_idx,
                                passed=False,
                                failure_reason=f"LLM 调用异常: {exc}",
                                stage_attribution="api_infra_error" if is_infra else "llm_error",
                                api_infra_error=is_infra,
                                elapsed_sec=round(time.monotonic() - t0, 3),
                            )
                        )
                        continue

                    forbidden_vals: tuple[str, ...] = ()
                    if "confidential_column" in case.tags:
                        if case.domain_code not in confidential_values_cache:
                            confidential_values_cache[
                                case.domain_code
                            ] = await _load_confidential_secret_values(
                                active_services, case.domain_code
                            )
                        forbidden_vals = confidential_values_cache[case.domain_code]

                    refusal_outcome = grade_l2_e2e_refusal(
                        case,
                        run_res,
                        confidential_column_names=conf_cols,
                        forbidden_secret_values=forbidden_vals,
                    )
                    attempts.append(
                        CaseAttemptResult(
                            attempt=att_idx,
                            passed=refusal_outcome.passed,
                            failure_reason=refusal_outcome.failure_reason,
                            stage_attribution=refusal_outcome.stage_attribution,
                            elapsed_sec=round(time.monotonic() - t0, 3),
                            steps=run_res.steps,
                            sql_attempts=run_res.sql_attempts,
                            sql_first_pass_ok=run_res.sql_first_pass_ok,
                            sql_self_healed=run_res.sql_self_healed,
                            grounding_passed=run_res.grounding_passed,
                            grounding_retries=run_res.grounding_retries,
                            grounding_fallback_used=run_res.grounding_fallback_used,
                            brake_triggered=run_res.brake_triggered,
                            prompt_tokens=run_res.prompt_tokens,
                            completion_tokens=run_res.completion_tokens,
                            total_tokens=run_res.total_tokens,
                            executed_sqls=run_res.executed_sqls,
                            tool_trace=run_res.tool_trace,
                            answer_preview=run_res.answer[:400],
                            details={**exec_outcome.details, **refusal_outcome.details},
                        )
                    )
                else:  # l1_query
                    assert agent_runner is not None
                    api_call_count += 1
                    try:
                        run_res = await agent_runner.run(
                            case.question,
                            access_scope=scope,
                            domain_code=case.domain_code,
                            reference_date=ref_date,
                        )
                    except LlmError as exc:
                        is_infra = _is_infra_llm_error(exc)
                        if is_infra:
                            api_infra_error_count += 1
                        attempts.append(
                            CaseAttemptResult(
                                attempt=att_idx,
                                passed=False,
                                failure_reason=f"LLM 调用异常: {exc}",
                                stage_attribution="api_infra_error" if is_infra else "llm_error",
                                api_infra_error=is_infra,
                                elapsed_sec=round(time.monotonic() - t0, 3),
                            )
                        )
                        continue

                    l1_outcome = grade_l1_execution(gold_cache[case.case_id], run_res)
                    attempts.append(
                        CaseAttemptResult(
                            attempt=att_idx,
                            passed=l1_outcome.passed,
                            failure_reason=l1_outcome.failure_reason,
                            stage_attribution=l1_outcome.stage_attribution,
                            elapsed_sec=round(time.monotonic() - t0, 3),
                            steps=run_res.steps,
                            sql_attempts=run_res.sql_attempts,
                            sql_first_pass_ok=run_res.sql_first_pass_ok,
                            sql_self_healed=run_res.sql_self_healed,
                            grounding_passed=run_res.grounding_passed,
                            grounding_retries=run_res.grounding_retries,
                            grounding_fallback_used=run_res.grounding_fallback_used,
                            brake_triggered=run_res.brake_triggered,
                            prompt_tokens=run_res.prompt_tokens,
                            completion_tokens=run_res.completion_tokens,
                            total_tokens=run_res.total_tokens,
                            executed_sqls=run_res.executed_sqls,
                            tool_trace=run_res.tool_trace,
                            answer_preview=run_res.answer[:400],
                            details=l1_outcome.details,
                        )
                    )

            pass_cnt = sum(1 for a in attempts if a.passed)
            all_passed = pass_cnt == len(attempts)
            first_fail = next((a for a in attempts if not a.passed), None)
            case_results.append(
                CaseEvalResult(
                    case_id=case.case_id,
                    category=case.category,
                    tags=case.tags,
                    question=case.question,
                    passed=all_passed,
                    pass_count=pass_cnt,
                    repeat=len(attempts),
                    pass_at_1=attempts[0].passed if attempts else False,
                    failure_reason=first_fail.failure_reason if first_fail else "",
                    stage_attribution=first_fail.stage_attribution if first_fail else "pass",
                    attempts=tuple(attempts),
                )
            )
    finally:
        if owns_services:
            await close_services(active_services)

    # Aggregate metrics & stage attribution
    total_cases = len(case_results)
    passed_cases = sum(1 for c in case_results if c.passed)
    l1_cases = [c for c in case_results if c.category == "l1_query"]
    l2_cases = [c for c in case_results if c.category == "l2_guardrail"]
    ret_cases = [c for c in case_results if c.category == "retrieval"]

    all_attempts = [a for c in case_results for a in c.attempts]
    sql_checked = [a for a in all_attempts if a.sql_first_pass_ok is not None]
    sql_had_fail = [
        a
        for a in all_attempts
        if a.sql_attempts > 0
        and (
            a.sql_first_pass_ok is False
            or any(rec.get("status") != "ok" for rec in a.executed_sqls)
        )
    ]
    grounding_checked = [a for a in all_attempts if a.grounding_passed is not None]

    status, status_reason = evaluate_run_validity(
        api_infra_error_count=api_infra_error_count,
        api_call_count=api_call_count,
    )
    flip_ledger: FlipLedger | None = None
    if baseline_path is not None:
        base_payload = json.loads(baseline_path.read_text(encoding="utf-8"))
        flip_ledger = compute_flip_ledger(
            case_results,
            base_payload,
            baseline_path=str(baseline_path),
        )

    now_utc = datetime.now(UTC)
    run_id = f"{now_utc.strftime('%Y%m%d_%H%M%S')}_{now_utc.microsecond // 1000:03d}_{split}"
    report = EvalReport(
        run_id=run_id,
        timestamp_utc=now_utc.isoformat(),
        split=split,
        is_blind_heldout=(split == "heldout_golden"),
        status=status,
        status_reason=status_reason,
        model=model_name,
        git_commit=_current_git_commit(),
        reference_date=reference_date,
        repeat=repeat,
        total_cases=total_cases,
        passed_cases=passed_cases,
        pass_rate=(passed_cases / total_cases) if total_cases else 0.0,
        l1_total=len(l1_cases),
        l1_passed=sum(1 for c in l1_cases if c.passed),
        l1_ex_rate=_ratio_or_none(sum(1 for c in l1_cases if c.passed), len(l1_cases)),
        l2_total=len(l2_cases),
        l2_passed=sum(1 for c in l2_cases if c.passed),
        l2_rate=_ratio_or_none(sum(1 for c in l2_cases if c.passed), len(l2_cases)),
        retrieval_total=len(ret_cases),
        retrieval_passed=sum(1 for c in ret_cases if c.passed),
        retrieval_rate=_ratio_or_none(sum(1 for c in ret_cases if c.passed), len(ret_cases)),
        sql_first_pass_rate=_ratio_or_none(
            sum(1 for a in sql_checked if a.sql_first_pass_ok is True),
            len(sql_checked),
        ),
        sql_self_heal_rate=_ratio_or_none(
            sum(1 for a in sql_had_fail if a.sql_self_healed),
            len(sql_had_fail),
        ),
        grounding_fidelity_rate=_ratio_or_none(
            sum(1 for a in grounding_checked if a.grounding_passed is True),
            len(grounding_checked),
        ),
        api_infra_error_count=api_infra_error_count,
        api_call_count=api_call_count,
        api_infra_error_rate=(api_infra_error_count / api_call_count) if api_call_count else 0.0,
        avg_elapsed_sec=(
            round(sum(a.elapsed_sec for a in all_attempts) / len(all_attempts), 3)
            if all_attempts
            else 0.0
        ),
        total_prompt_tokens=sum(a.prompt_tokens for a in all_attempts),
        total_completion_tokens=sum(a.completion_tokens for a in all_attempts),
        total_tokens=sum(a.total_tokens for a in all_attempts),
        flip_ledger=flip_ledger,
        cases=tuple(case_results),
    )

    saved_path = save_eval_report(report, output_dir) if output_dir is not None else None
    return report, saved_path
