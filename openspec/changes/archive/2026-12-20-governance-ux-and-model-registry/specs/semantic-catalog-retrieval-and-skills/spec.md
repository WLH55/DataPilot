## ADDED Requirements

### Requirement: Read-Only Datasource Scan Preview with Schema-Drift Diffing
The system SHALL expose `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-preview` to execute `SemanticDrafter.draft_tables()` in read-only mode without modifying PostgreSQL, diffing each discovered table against existing `semantic_tables` by `(datasource_id, table_fqn)` and `schema_fingerprint`.

#### Scenario: Preview classifies discovered tables as new, unchanged, or drifted without persisting
- **WHEN** a platform super-admin calls `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-preview`
- **THEN** zero rows are inserted or updated in PostgreSQL
- **AND** the response returns candidate `TableCatalogEntry` and `ValueAnchor` records, `sampling_circuit_opened`, `errors`, and per-table diff metadata including `sync_state` (`new`, `unchanged`, or `drifted`), `existing_status`, `added_columns`, and `removed_columns`

### Requirement: Selective Review-Confirmed Semantic Draft Commit
The system SHALL expose `POST /api/v1/admin/semantic/datasources/{datasource_id}/draft-commit` to idempotently persist only the admin-selected, reviewed tables and matching value anchors with an explicit `target_status` (`draft` or `certified`) and optional `rebuild_embeddings` flag, while keeping the existing `/draft` endpoint intact for backward compatibility.

#### Scenario: Committing selected reviewed tables persists only approved assets
- **WHEN** a super-admin submits selected tables (optionally with edited `display_name`, `table_role`, optional partition settings, and column `is_forbidden` / `is_pii` / `additivity` / `description` flags) and `target_status` to `draft-commit`
- **THEN** only the submitted tables and their associated value anchors are upserted into PostgreSQL (unselected discovered tables are ignored)
- **AND** already-`certified` table/column metadata is preserved unless explicitly edited, and optional `rebuild_embeddings=true` indexes active assets if an `embed` model is enabled

#### Scenario: Draft commit response enables filtered review inside Semantic Catalog
- **WHEN** `draft-commit` succeeds in the governance console
- **THEN** the response returns committed counts (`tables_committed`, `columns_committed`, `value_anchors_upserted`, `drifted_tables`, optional `embedding_result`) and the UI exposes a one-click jump switching to the Semantic Catalog pre-filtered by `datasource_id` and `status`

### Requirement: Semantic Asset Status Filtering and Optional Partition Protection
The Semantic Catalog table listing SHALL support filtering by `status` (`all`, `draft`, `certified`, `incompatible`), and table authoring forms SHALL treat partition/time range pruning as an explicit optional configuration (`partition_column` and `max_partition_span_days` nullable).

#### Scenario: Dimension tables persist cleanly without forced partition fields
- **WHEN** an administrator creates or edits a `dimension` table (or a small unpartitioned `fact` table) with the optional partition-protection toggle disabled
- **THEN** the UI hides mandatory partition inputs and submits `partition_column=null` and `max_partition_span_days=null`, avoiding spurious `90`-day or `DATE` defaults
- **AND** when the toggle is enabled, `partition_column` is selected from that table's catalog columns via cascading dropdown
