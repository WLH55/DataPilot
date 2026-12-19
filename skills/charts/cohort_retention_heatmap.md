---
name: Cohort Retention Heatmap
description: Matrix visualization of retention or repeat-activity ratios across acquisition cohorts and lifecycle periods.
version: 1
---

# Cohort Retention Heatmap

## When to Use
- Comparing how user cohorts acquired in different periods retain or repeat key actions across successive lifecycle offsets (such as Day 1, Day 7, Day 30, or Month 1 to Month 12).

## Encoding Requirements
- `series`: Cohort identifier (such as acquisition date, week, or month).
- `x`: Lifecycle offset bucket (period index since cohort start).
- `y`: Single retention ratio or active-share measure in `[0, 1]`.

## Interpretation Guardrails
- Exclude incomplete right-edge lifecycle cells whose maturity window has not yet closed, or explicitly annotate them as partial.
- Do not average cohort retention rates unweighted across cohorts of different initial sizes; weight by cohort base size when summarizing.
