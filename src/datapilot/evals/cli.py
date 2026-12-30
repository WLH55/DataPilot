"""CLI for running the strictly isolated 44-case DataPilot evaluation suite."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from datapilot.core.errors import DataPilotError
from datapilot.evals.models import DEFAULT_EVAL_OUTPUT_DIR, DEFAULT_EVAL_REFERENCE_DATE
from datapilot.evals.runner import format_eval_report, run_eval_suite

__all__ = ["build_parser", "main"]


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for `python -m datapilot.evals`."""
    parser = argparse.ArgumentParser(
        prog="python -m datapilot.evals",
        description="DataPilot live 44-case evaluation runner (defaults strictly to dev_tuning)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run evaluation suite and persist ledger to .eval_runs/")
    p_run.add_argument(
        "--split",
        choices=("dev_tuning", "heldout_golden"),
        default="dev_tuning",
        help="Dataset split (default: dev_tuning; heldout_golden must be explicit)",
    )
    p_run.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Number of repeated runs per LLM case to measure pass^k (default: 1)",
    )
    p_run.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="Path to a prior .eval_runs/*.json ledger for FIXED/BROKE diff",
    )
    p_run.add_argument(
        "--case-id",
        dest="case_ids",
        action="append",
        default=[],
        help="Optional repeatable case_id filter for targeted debugging",
    )
    p_run.add_argument(
        "--category",
        dest="categories",
        action="append",
        choices=("l1_query", "l2_guardrail", "retrieval"),
        default=[],
        help="Optional repeatable category filter",
    )
    p_run.add_argument(
        "--reference-date",
        default=DEFAULT_EVAL_REFERENCE_DATE,
        help=f"Evaluation reference date YYYY-MM-DD (default: {DEFAULT_EVAL_REFERENCE_DATE})",
    )
    p_run.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_EVAL_OUTPUT_DIR,
        help="Directory for saving timestamped JSON ledgers (default: .eval_runs)",
    )
    p_run.add_argument(
        "--database-url",
        default=None,
        help="Override PostgreSQL DSN (defaults to DATAPILOT_DATABASE_URL)",
    )
    return parser


def _run_async(coro: Any) -> Any:
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for `uv run python -m datapilot.evals run`."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "run":
            report, saved_path = _run_async(
                run_eval_suite(
                    split=args.split,
                    repeat=args.repeat,
                    baseline_path=args.baseline,
                    case_ids=args.case_ids or None,
                    categories=args.categories or None,
                    reference_date=args.reference_date,
                    output_dir=args.output_dir,
                    database_url=args.database_url,
                )
            )
            print(format_eval_report(report, saved_path=saved_path))
            return 2 if report.status == "INVALID_RUN" else 0
    except (DataPilotError, ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"评测失败: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
