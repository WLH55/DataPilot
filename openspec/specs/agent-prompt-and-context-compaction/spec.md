# agent-prompt-and-context-compaction Specification

## Purpose

TBD - created by archiving change agent-core-orchestrator. Update after archive.

## Requirements

### Requirement: Three-Segment KV-Cache-Friendly PromptComposer
The system SHALL assemble model inputs using a `PromptComposer` divided into three strictly ordered segments: (1) a static prefix containing core role discipline, mode rules, and JSON schemas/instructions strictly for currently active tools (omitting instructions for inactive tools such as `run_python_sandbox` and omitting heavy analysis SOP directory entries under `FAST_POLICY`); (2) a protected working-memory board containing only dynamically retrieved certified metrics, business rules, overlapping events, resolved active preferences (explicitly fenced as display/filter-only), and the live `DataObject` lineage manifest; and (3) the compressible conversation/tool history.

#### Scenario: Inactive tools are pruned from system prompt
- **WHEN** `PromptComposer` renders a prompt under `FAST_POLICY` (where `run_python_sandbox` is unavailable and analysis SOPs are disabled)
- **THEN** the static prefix contains zero references to `run_python_sandbox` and excludes analysis SOP skill catalog entries, while keeping the static prefix byte-identical across consecutive turns in the same mode

#### Scenario: Active preferences are scope-fenced against metric override
- **WHEN** resolved active user/department preferences are rendered into the protected working-memory board
- **THEN** they are wrapped in an explicit boundary declaring that preferences govern display/formatting/default filters only and MUST NOT override certified enterprise metrics or security rules

### Requirement: Sixty-Percent Three-Tier Context Compaction
Before every LLM turn, the orchestrator SHALL evaluate token utilization via `datapilot.llm.tokens.check_context_budget(protected_tokens, history_tokens, max_context_tokens)`. When `should_fold` is `True` (default `>= 0.60`), `ContextCompactor` MUST execute a graduated compaction sequence without ever trimming `protected_tokens` or the most recent `recent_turns_to_keep` (default `3`) turns:
1. Tier 1 (continuous offloading): tool previews remain bounded to 40 rows / `8,000` chars with full data persisted in Parquet.
2. Tier 2 (0-Token observation masking): replace oversized tool outputs older than `recent_turns_to_keep` with single-line deterministic anchor summaries preserving `obj_id`, row counts, column names, or error resolution notes.
3. Tier 3 (`Fast`-role rolling summary): only if utilization remains `>= fold_threshold_ratio` after Tier 2 masking, summarize the oldest completed dialogue window via `ModelRole.FAST` into a structured memo that MUST retain confirmed user constraints, live `obj_id`s with columns, verified findings, and open todos.

#### Scenario: Tier 2 zero-token observation masking suffices without calling Fast model
- **WHEN** context utilization crosses 60% due to verbose `retrieve_context`, `load_skill`, old SQL error traces, and 40-row preview tables from earlier turns
- **THEN** `ContextCompactor` masks those old tool outputs into compact anchor lines with zero LLM calls, drops utilization below 60%, leaves `protected_tokens` and the last 3 turns intact, and records `compaction_tier="observation_masking"`

#### Scenario: Tier 3 Fast-model rolling summary activates when Tier 2 is insufficient
- **WHEN** utilization remains `>= 60%` even after Tier 2 masking during a long multi-turn conversation
- **THEN** `ContextCompactor` invokes `LlmRouter.chat(ModelRole.FAST, ...)` to compress the oldest completed turns into a structured rolling summary while keeping `protected_tokens` and the most recent turns verbatim

#### Scenario: Protected semantic rules survive repeated compactions
- **WHEN** a session triggers both Tier 2 masking and Tier 3 rolling summary
- **THEN** dynamically retrieved business caveats (such as attribution maturity windows), certified metric formulas, active preferences, and live `obj_id` lineage entries remain verbatim in the protected board
