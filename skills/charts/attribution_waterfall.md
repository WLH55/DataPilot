---
name: Attribution Waterfall
description: Variance bridge decomposing a baseline-to-target metric change into additive positive and negative factor contributions.
version: 1
---

# Attribution Waterfall

## When to Use
- Explaining how an additive metric moved from a baseline period to a target period by showing each driver segment's positive or negative contribution to the net delta.

## Encoding Requirements
- `x`: Ordered bridge categories (Baseline, driver factors, Residual/Other, Target).
- `y`: Single additive delta or bridge value measure.

## Interpretation Guardrails
- Confirm that Baseline plus the sum of all intermediate factor contributions reconciles exactly with Target before presenting the chart.
- Group long-tail minor contributors into a single Residual bucket so the bridge stays concise and readable.
