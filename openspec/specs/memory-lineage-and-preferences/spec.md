# memory-lineage-and-preferences Specification

## Purpose

TBD - created by archiving change db-semantic-and-llm-foundation. Update after archive.

## Requirements

### Requirement: DataObject Lineage Graph and Partial Invalidation Planner
`LineageManager` MUST persist `DataObjectMeta` lineage records (including `upstream_ids`, `filter_signature`, `created_at`, and `expires_at`) and compute deterministic partial invalidation plans when upstream objects change, TTL expires (default 24h), or a calendar day boundary is crossed.

#### Scenario: Modifying one upstream branch preserves unaffected siblings
- **WHEN** `obj_3` depends on `obj_1` and `obj_2`, and `obj_2` is modified with a new filter
- **THEN** `plan_invalidation` marks `obj_2` and `obj_3` stale while reporting `obj_1` as reusable

#### Scenario: Expired and cross-day objects are flagged stale
- **WHEN** a `DataObject` exceeds its 24h TTL or crosses a calendar date boundary under cross-day checking
- **THEN** `plan_invalidation` marks that object and its transitive descendants stale with explicit reasons

### Requirement: Explicit-Confirmation Scoped Preference Memory
`PreferenceManager` MUST enforce an explicit `proposed -> active` confirmation workflow, reject attempts to override enterprise certified metrics or security/RLS policies, retrieve only active preferences scoped to the current user and department (bounded count, no vector scan), mark untouched preferences `dormant` after 90 days, supersede conflicting keys within the same scope, and resolve conflicts in strict priority order: `current_instruction > user > department`.

#### Scenario: Current instruction overrides user preference and user overrides department
- **WHEN** a department preference, a confirmed user preference, and an explicit current-turn instruction all target the same preference key
- **THEN** `resolve_preferences` selects the current-turn instruction over the user preference, and the user preference over the department preference

#### Scenario: Confirming a new preference supersedes the prior active value
- **WHEN** a user confirms a new preference with an existing `(scope, owner_id, preference_key)`
- **THEN** the prior active preference transitions to `superseded` and the new one becomes `active`

#### Scenario: Preference cannot override enterprise certified metric or RLS policy
- **WHEN** a proposal targets a reserved enterprise metric or security/RLS namespace
- **THEN** `PreferenceManager.propose()` raises `FailClosedError`
