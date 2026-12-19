---
name: Dual-Axis Volume & Efficiency Rate
description: Compare an additive volume or spend measure on the primary axis against a non-additive efficiency rate on the secondary axis.
version: 1
---

# Dual-Axis Volume & Efficiency Rate

## When to Use
- Visualizing how an additive scale metric (such as total spend, impressions, or orders) moves alongside a non-additive ratio or efficiency metric (such as conversion rate, click-through rate, or return ratio) across time or categories.

## Encoding Requirements
- `x`: Ordered temporal or categorical axis dimension.
- `y`: One or more additive volume/spend measures rendered on the primary left axis.
- `y2`: One or more non-additive ratio or efficiency measures rendered on the secondary right axis.

## Interpretation Guardrails
- Never stack or sum secondary-axis rate metrics across groups; always compute rates from aggregated numerator and denominator totals.
- Verify both axis scales start at meaningful baselines before drawing visual slope comparisons.
