---
skill_key: mix_shift_decomposition_sop
name: Mix-Shift Decomposition SOP
description: Generic workflow separating within-segment performance changes from segment weight mix shifts to prevent Simpson's Paradox misattribution.
version: 1
tags:
  - mix_shift
  - decomposition
  - rate_analysis
---

# Mix-Shift Decomposition SOP

## Objective
Decompose the overall change in any ratio or weighted average metric into within-segment rate effect, segment composition (mix) effect, and interaction residual so structural traffic shifts are never mistaken for operational degradation.

## Execution Steps
1. **Fetch Additive Building Blocks**: Query additive numerator and denominator totals by segment for both baseline and target periods rather than reading pre-averaged rate columns.
2. **Verify Segment Coverage**: Confirm every segment present in either period is retained (treating absent cells as zero weight) so segment weights sum to 100% in both periods.
3. **Compute Overall & Segment Rates**: Derive baseline rate, target rate, baseline denominator share, and target denominator share per segment.
4. **Separate Rate Effect vs. Mix Effect**:
   - **Within-Segment Rate Effect**: Sum of baseline weight multiplied by segment rate change across all segments.
   - **Composition (Mix) Effect**: Sum of weight change multiplied by baseline segment rate across all segments.
   - **Interaction Residual**: Sum of weight change multiplied by segment rate change, verifying all three parts reconcile exactly to the overall rate delta.
5. **Classify the Dominant Mechanism**: Highlight whether most of the headline movement came from broad within-segment rate changes or from denominator volume shifting toward higher- or lower-rate segments.
6. **Recommend Actionable Follow-Up**: Pair any mix-driven shift with a volume bridge chart and isolate true rate outliers for targeted remediation.
