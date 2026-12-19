---
name: Conversion Funnel
description: Ordered multi-stage drop-off chart tracking additive user or event counts across sequential workflow steps.
version: 1
---

# Conversion Funnel

## When to Use
- Measuring step-by-step progression and drop-off bottlenecks across a strictly ordered sequence of stages (such as visit, signup, activation, and checkout).

## Encoding Requirements
- `x`: Ordered funnel stage label.
- `y`: Single additive or semi-additive stage count (never a non-additive ratio).

## Interpretation Guardrails
- Keep stage ordering strictly aligned with the business sequence rather than sorting arbitrarily by count when anomalous jumps indicate tracking discrepancies.
- Annotate both step-to-step conversion and cumulative conversion from stage 1 in accompanying commentary.
