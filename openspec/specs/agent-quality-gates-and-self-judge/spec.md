# agent-quality-gates-and-self-judge Specification

## Purpose

TBD - created by archiving change agent-core-orchestrator. Update after archive.

## Requirements

### Requirement: Mandatory Zero-Token Number Provenance Gate Across Fast and Deep
Before delivering any final analytical response under either `FAST_POLICY` or `DEEP_POLICY`, the orchestrator MUST run `DataExecutor.verify_answer_numbers()` against all active `DataObjectMeta` artifacts produced or referenced in the turn. If any ungrounded number is detected, the orchestrator MUST return the exact ungrounded numbers to the main brain for at most one rewrite attempt; if the rewritten text still fails verification, the orchestrator MUST deterministically fall back to `DataExecutor.format_grounded_fallback_summary()`.

#### Scenario: Ungrounded number caught and fixed on single rewrite
- **WHEN** the agent drafts a response containing a fabricated metric value `3.45%` absent from `obj_1.parquet`
- **THEN** `verify_answer_numbers()` returns `passed=False, ungrounded_numbers=(3.45,)`, the orchestrator prompts one rewrite, re-verifies the corrected text as `passed=True`, and emits the verified report

#### Scenario: Repeated hallucination triggers deterministic Parquet fallback
- **WHEN** the rewritten answer still contains an ungrounded number
- **THEN** the orchestrator discards the unverified prose and delivers the deterministic Parquet summary table from `format_grounded_fallback_summary()` with zero ungrounded figures

### Requirement: Deep Mode Independent-Context Self-Judge Post-Hook
Under `DEEP_POLICY` (`enable_self_judge=True`), after a draft report passes 0-Token number grounding, the orchestrator SHALL invoke an isolated `Self-Judge` using `ModelRole.JUDGE` in a fresh message context containing ONLY the user question, retrieved business rules/events, active `DataObject` schema/preview summaries, and the draft report (strictly excluding main-brain chain-of-thought and prior tool trial-and-error logs). `Self-Judge` MUST audit for: (1) statistical logic errors (such as adding means across overlapping cohorts or omitting active attribution maturity caveats) and (2) unverified causal claims lacking underlying control-group proof (requiring downgrade to "待核实线索").

#### Scenario: Self-Judge catches causal overclaim and triggers one revision
- **WHEN** a Deep draft asserts an unverified business event as the definitive root cause without causal proof
- **THEN** `Self-Judge` returns `passed=False` with structured findings; the main brain revises the draft once (downgrading the claim to "高嫌疑待核实线索"), re-passes 0-Token number grounding, and passes final delivery

#### Scenario: Residual judge warning or judge outage attaches mandatory risk banner
- **WHEN** `Self-Judge` still flags a residual issue after 1 revision, OR `LlmRouter.chat(ModelRole.JUDGE, ...)` fails due to timeout/error
- **THEN** the orchestrator preserves the 0-Token-verified report and charts and prepends a mandatory visible "独立审计风险提示" disclaimer banner containing the residual findings or unavailability notice, recording the judge status in `audit_traces`

#### Scenario: Fast mode skips Self-Judge
- **WHEN** a turn executes under `FAST_POLICY` (`enable_self_judge=False`)
- **THEN** `LlmRouter.chat(ModelRole.JUDGE, ...)` is called zero times while 0-Token `verify_answer_numbers()` still executes
