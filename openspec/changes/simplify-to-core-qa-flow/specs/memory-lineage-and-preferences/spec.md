## ADDED Requirements

### Requirement: Session-Scoped DataObject Registry
The system SHALL record every `DataObjectMeta` produced by `run_warehouse_sql` or `run_duckdb_sql` with its `session_id`, owner `user_id`, Parquet path, columns, row count, and `upstream_ids`, and SHALL resolve objects by `obj_id` only within the owner's sessions. There MUST be no invalidation or recompute planner.

#### Scenario: DuckDB tool only resolves objects of the current session
- **WHEN** `run_duckdb_sql` references an `obj_id` from another user's session
- **THEN** the lookup fails as a recoverable error and no data is read

## REMOVED Requirements

### Requirement: DataObject Lineage Graph and Partial Invalidation Planner
**Reason**: There is no replace/invalidation workflow on the main flow; each question queries fresh data.
**Migration**: Replaced by "Session-Scoped DataObject Registry"; `upstream_ids` is still recorded for auditability.

### Requirement: Explicit-Confirmation Scoped Preference Memory
**Reason**: Preference memory, its 14 reserved namespaces, and its anti-tampering scan are not needed by the main flow.
**Migration**: `memory/preferences.py`, the `user_preferences` table, and the preference endpoints are deleted; reintroduce later as a separate change if needed.
