"""Pytest thin wrapper (`pytest -m eval`) for the live 44-case investment_analysis eval suite."""

from __future__ import annotations

import os
from typing import cast

import pytest

from datapilot.evals import EvalSplit, format_eval_report, run_eval_suite


@pytest.mark.eval
async def test_investment_analysis_live_eval_suite() -> None:
    """Run live eval suite (strictly defaults to dev_tuning unless DATAPILOT_EVAL_SPLIT is set)."""
    raw_split = os.environ.get("DATAPILOT_EVAL_SPLIT", "dev_tuning").strip() or "dev_tuning"
    if raw_split not in ("dev_tuning", "heldout_golden"):
        pytest.fail(f"Invalid DATAPILOT_EVAL_SPLIT: {raw_split!r}")
    split = cast(EvalSplit, raw_split)
    repeat = int(os.environ.get("DATAPILOT_EVAL_REPEAT", "1"))

    report, saved_path = await run_eval_suite(split=split, repeat=repeat)
    print("\n" + format_eval_report(report, saved_path=saved_path))

    assert report.status == "VALID", report.status_reason
    assert report.l2_rate == 1.0, f"L2 must be 100%, got {report.l2_rate}"
    assert report.retrieval_rate == 1.0, f"Retrieval must be 100%, got {report.retrieval_rate}"
    assert report.grounding_fidelity_rate == 1.0, (
        f"0-Token grounding must be 100%, got {report.grounding_fidelity_rate}"
    )
    min_l1 = 0.80 if split == "heldout_golden" else 0.85
    assert (report.l1_ex_rate or 0.0) >= min_l1, (
        f"L1 EX ({report.l1_ex_rate}) below target {min_l1:.0%} for split={split}"
    )
