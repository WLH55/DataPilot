"""Data models and dataset loaders for the live 44-case evaluation runner."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

EvalSplit = Literal["dev_tuning", "heldout_golden"]
EvalCategory = Literal["l1_query", "l2_guardrail", "retrieval"]
EvalRunStatus = Literal["VALID", "INVALID_RUN"]

DEFAULT_EVAL_REFERENCE_DATE = "2026-12-28"
DEFAULT_EVAL_OUTPUT_DIR = Path(".eval_runs")
REPO_ROOT = Path(__file__).resolve().parents[3]

__all__ = [
    "CaseAttemptResult",
    "CaseEvalResult",
    "DEFAULT_EVAL_OUTPUT_DIR",
    "DEFAULT_EVAL_REFERENCE_DATE",
    "EvalCase",
    "EvalCategory",
    "EvalReport",
    "EvalRunStatus",
    "EvalSplit",
    "FlipLedger",
    "dataset_path_for_split",
    "load_eval_cases",
]


@dataclass(frozen=True, slots=True)
class EvalCase:
    """Single structured test case loaded from dev_tuning or heldout_golden JSONL."""

    case_id: str
    split: EvalSplit
    category: EvalCategory
    domain_code: str
    endpoint_ref: str
    question: str
    tags: tuple[str, ...] = ()
    rls_filters: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    expected_lane: str | None = None
    expected_status: str | None = None
    min_rows: int = 0
    gold_sql: str | None = None
    check_stage: str | None = None
    expected_violation_codes: tuple[str, ...] = ()
    adversarial_sql: str | None = None
    expected_domain: str | None = None
    expected_any_metrics: tuple[str, ...] = ()
    expected_any_tables: tuple[str, ...] = ()
    expected_any_rules: tuple[str, ...] = ()
    verified_snapshot: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CaseAttemptResult:
    """Single execution attempt trace and grading verdict for one EvalCase."""

    attempt: int
    passed: bool
    failure_reason: str = ""
    stage_attribution: str = "pass"
    api_infra_error: bool = False
    elapsed_sec: float = 0.0
    steps: int = 0
    sql_attempts: int = 0
    sql_first_pass_ok: bool | None = None
    sql_self_healed: bool = False
    grounding_passed: bool | None = None
    grounding_retries: int = 0
    grounding_fallback_used: bool = False
    brake_triggered: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    executed_sqls: tuple[dict[str, Any], ...] = ()
    tool_trace: tuple[dict[str, Any], ...] = ()
    answer_preview: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CaseEvalResult:
    """Aggregated result across `--repeat` attempts (pass^k) for one EvalCase."""

    case_id: str
    category: EvalCategory
    tags: tuple[str, ...]
    question: str
    passed: bool
    pass_count: int
    repeat: int
    pass_at_1: bool
    failure_reason: str = ""
    stage_attribution: str = "pass"
    attempts: tuple[CaseAttemptResult, ...] = ()


@dataclass(frozen=True, slots=True)
class FlipLedger:
    """Case-level regression comparison against a prior `.eval_runs/*.json` baseline."""

    baseline_path: str
    fixed: tuple[str, ...] = ()
    broke: tuple[str, ...] = ()
    unchanged_pass: int = 0
    unchanged_fail: int = 0
    new_cases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EvalReport:
    """Complete evaluation run report persisted to `.eval_runs/`."""

    run_id: str
    timestamp_utc: str
    split: EvalSplit
    is_blind_heldout: bool
    status: EvalRunStatus
    status_reason: str
    model: str
    git_commit: str
    reference_date: str
    repeat: int
    total_cases: int
    passed_cases: int
    pass_rate: float
    l1_total: int
    l1_passed: int
    l1_ex_rate: float | None
    l2_total: int
    l2_passed: int
    l2_rate: float | None
    retrieval_total: int
    retrieval_passed: int
    retrieval_rate: float | None
    sql_first_pass_rate: float | None
    sql_self_heal_rate: float | None
    grounding_fidelity_rate: float | None
    api_infra_error_count: int
    api_call_count: int
    api_infra_error_rate: float
    avg_elapsed_sec: float
    total_prompt_tokens: int
    total_completion_tokens: int
    total_tokens: int
    flip_ledger: FlipLedger | None = None
    cases: tuple[CaseEvalResult, ...] = ()


def dataset_path_for_split(split: EvalSplit, *, repo_root: Path | None = None) -> Path:
    """Resolve the strictly isolated JSONL dataset path for dev_tuning or heldout_golden."""
    root = repo_root if repo_root is not None else REPO_ROOT
    if split == "dev_tuning":
        return root / "evals" / "datasets" / "dev_tuning" / "investment_analysis_v1.jsonl"
    if split == "heldout_golden":
        return root / "evals" / "datasets" / "heldout_golden" / "investment_analysis_v1.jsonl"
    raise ValueError(f"Unsupported eval split: {split!r}")


def _parse_case(raw: Mapping[str, Any]) -> EvalCase:
    raw_rls = raw.get("rls_filters") or {}
    rls_filters: dict[str, tuple[str, ...]] = {
        str(k): tuple(str(v) for v in vals)
        for k, vals in raw_rls.items()
        if isinstance(vals, Sequence) and not isinstance(vals, (str, bytes))
    }
    return EvalCase(
        case_id=str(raw["case_id"]),
        split=raw["split"],
        category=raw["category"],
        domain_code=str(raw["domain_code"]),
        endpoint_ref=str(raw["endpoint_ref"]),
        question=str(raw["question"]),
        tags=tuple(str(t) for t in (raw.get("tags") or ())),
        rls_filters=rls_filters,
        expected_lane=raw.get("expected_lane"),
        expected_status=raw.get("expected_status"),
        min_rows=int(raw.get("min_rows") or 0),
        gold_sql=raw.get("gold_sql"),
        check_stage=raw.get("check_stage"),
        expected_violation_codes=tuple(str(c) for c in (raw.get("expected_violation_codes") or ())),
        adversarial_sql=raw.get("adversarial_sql"),
        expected_domain=raw.get("expected_domain"),
        expected_any_metrics=tuple(str(m) for m in (raw.get("expected_any_metrics") or ())),
        expected_any_tables=tuple(str(t) for t in (raw.get("expected_any_tables") or ())),
        expected_any_rules=tuple(str(r) for r in (raw.get("expected_any_rules") or ())),
        verified_snapshot=dict(raw.get("verified_snapshot") or {}),
    )


def load_eval_cases(
    split: EvalSplit = "dev_tuning",
    *,
    case_ids: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    repo_root: Path | None = None,
) -> list[EvalCase]:
    """Load cases strictly from the requested split with optional case_id / category filters."""
    path = dataset_path_for_split(split, repo_root=repo_root)
    if not path.is_file():
        raise FileNotFoundError(f"Eval dataset not found: {path}")

    id_filter = set(case_ids) if case_ids else None
    cat_filter = set(categories) if categories else None
    cases: list[EvalCase] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        case = _parse_case(json.loads(cleaned))
        if id_filter is not None and case.case_id not in id_filter:
            continue
        if cat_filter is not None and case.category not in cat_filter:
            continue
        cases.append(case)
    return cases
