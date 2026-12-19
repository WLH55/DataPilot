---
skill_key: anomaly_attribution_sop
name: Anomaly Attribution SOP
description: Generic root-cause analysis workflow for investigating unexpected spikes, drops, or trend breaks in governed metrics.
version: 1
tags:
  - anomaly
  - root_cause
  - attribution
---

# Anomaly Attribution SOP

## Objective
Identify whether an observed metric movement reflects a data artifact, a known operational event, or a genuine segment-level behavioral shift, and quantify each driver's exact contribution.

## Execution Steps
1. **Lock Metric Contract & Window**: Confirm the governed metric definition, additivity class, required filters, and exact comparison vs. baseline windows from the semantic catalog.
2. **Screen Data Integrity & Events**: Check for incomplete trailing periods, attribution maturity caveats from active business rules, and overlapping business or operational events.
3. **Quantify Headline Delta**: Compute baseline total, current total, absolute delta, and relative change using properly aggregated numerators and denominators (never averaging pre-computed ratios).
4. **Rank Dimensional Drivers**: Break down the delta across top candidate dimensions (such as geography, channel, product, or platform) and measure each segment's share of the net movement.
5. **Drill Into Top Concentrators**: For the top 2-3 segments driving the bulk of the variance, separate volume change from rate change and check whether sub-segments reinforce or offset each other.
6. **Synthesize Grounded Findings**: Present headline movement, verified data/event caveats, top quantified contributors reconciling to total delta, and clear next diagnostic actions.
