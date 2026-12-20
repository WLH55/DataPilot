## ADDED Requirements

### Requirement: Mandatory Zero-Token Number Provenance Gate
Every final answer SHALL pass `verify_answer_numbers` against the turn's `DataObjectMeta` objects before `final_report` is emitted. On failure the agent MUST request exactly one rewrite from the model; if the rewrite still fails, it MUST emit `format_grounded_fallback_summary` output instead. The gate MUST NOT consume additional tokens beyond the single rewrite call.

#### Scenario: Ungrounded number triggers one rewrite then fallback
- **WHEN** both the first draft and the rewrite contain a number absent from the turn's data objects
- **THEN** the emitted `final_report` is the deterministic grounded fallback summary and contains no ungrounded number

## REMOVED Requirements

### Requirement: Mandatory Zero-Token Number Provenance Gate Across Fast and Deep
**Reason**: Fast/Deep modes are removed.
**Migration**: Replaced by "Mandatory Zero-Token Number Provenance Gate" under the single policy.

### Requirement: Deep Mode Independent-Context Self-Judge Post-Hook
**Reason**: The extra Judge LLM calls are not needed by the main flow; the number provenance gate already blocks fabricated numbers at zero cost.
**Migration**: None; `judge_status` and `risk_banner` fields are removed from events and persisted turns. A post-verify hook point remains in the loop for future reintroduction.
