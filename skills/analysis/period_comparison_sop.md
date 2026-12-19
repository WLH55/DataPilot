---
skill_key: period_comparison_sop
name: Period-over-Period Comparison SOP
description: Generic methodology for fair WoW, MoM, and YoY comparisons with calendar alignment, maturity checks, and event annotations.
version: 1
tags:
  - comparison
  - trend
  - wow_mom_yoy
---

# Period-over-Period Comparison SOP

## Objective
Produce apples-to-apples period comparisons (week-over-week, month-over-month, or year-over-year) that respect equal window lengths, day-of-week symmetry, and active semantic caveats.

## Execution Steps
1. **Align Comparable Windows**: Match equal day counts and day-of-week composition between target and baseline windows; flag partial in-progress periods or truncate the baseline symmetrically.
2. **Apply Semantic Rules & Events**: Incorporate active business rules (such as reporting delay or currency normalization caveats) and annotate overlapping calendar or operational events in either window.
3. **Aggregate Respecting Additivity**: Sum additive metrics across each window, keep semi-additive metrics at valid snapshot boundaries, and recompute non-additive ratios from window-level numerator and denominator sums.
4. **Report Both Absolute & Relative Deltas**: Show baseline value, current value, absolute difference, and percentage change (marking percentage-point changes explicitly for rate metrics and avoiding division by zero).
5. **Check Trend Consistency**: Inspect daily or weekly sub-series within both windows to distinguish sustained trajectory shifts from isolated single-day spikes.
6. **Deliver Concise Executive Summary**: Lead with the headline comparison and material caveats, followed by the top segment drivers explaining the period delta.
