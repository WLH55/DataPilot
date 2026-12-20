## ADDED Requirements

### Requirement: Stable-Prefix PromptComposer
`PromptComposer` SHALL build the model message list in a fixed order: (1) a static system prefix (role, SQL dialect rules, tool usage rules, chart rules, refusal rules), (2) the retrieved semantic assets rendered as compact text (tables/columns with `TableGuardrailSpec` hints, metrics with `routes[]`, terms, business rules, value anchors, certified few-shots), (3) truncated conversation history, and (4) the current question plus tool messages of this turn. It MUST accept optional extra sections as an extension point and MUST NOT hardcode business-specific rules.

#### Scenario: Static prefix is byte-identical across turns
- **WHEN** two different questions are composed for the same datasource configuration
- **THEN** the system prefix segment is byte-identical, and only the asset, history, and question segments differ

### Requirement: Token-Budgeted History Truncation
Before each model call, the agent SHALL measure the composed prompt with `TokenCounter` and, if it exceeds the configured context budget, drop the oldest history turns first while never dropping the system prefix, the retrieved assets, or tool messages of the current turn.

#### Scenario: Long session drops oldest turns only
- **WHEN** a session's composed prompt exceeds the budget because of 20 prior turns
- **THEN** the oldest turns are removed until the prompt fits, and the current turn's tool results remain intact

## REMOVED Requirements

### Requirement: Three-Segment KV-Cache-Friendly PromptComposer
**Reason**: The skill catalog and preference fence segments are removed along with their features.
**Migration**: Replaced by "Stable-Prefix PromptComposer".

### Requirement: Sixty-Percent Three-Tier Context Compaction
**Reason**: Single-question turns stay far below the threshold; the masking and rolling-summary tiers add an extra LLM call and complexity.
**Migration**: Replaced by "Token-Budgeted History Truncation".
