# semantic-catalog-retrieval-and-skills Specification

## Purpose

TBD - created by archiving change db-semantic-and-llm-foundation. Update after archive.

## Requirements

### Requirement: Generic DDL Lightweight Drafter
`SemanticDrafter` MUST inspect Doris and MySQL schemas via `WarehouseAdapter` (parsing Doris `UNIQUE/AGGREGATE/DUPLICATE KEY` & `PARTITION BY` and MySQL `PRIMARY KEY`), perform circuit-broken bounded value sampling (skipping PII and high-cardinality columns, stopping after 3 consecutive timeouts), infer verified `strptime` date formats and `distinct_ratio`, and produce `draft` catalog entries and `value_anchors` with zero hardcoded business formulas.

#### Scenario: Drafter generates draft tables and value anchors from live warehouse
- **WHEN** `SemanticDrafter` runs against a Doris or MySQL datasource
- **THEN** it persists `draft` table/column records, schema fingerprints, and non-PII `value_anchors` into PostgreSQL without modifying any already-`certified` business definitions

#### Scenario: Schema fingerprint detects column drift
- **WHEN** a re-drafted table has a removed column or changed column type compared to a certified snapshot
- **THEN** drift detection flags the affected semantic table/metric as `incompatible`

### Requirement: Per-Collection Same-ID Hybrid Semantic Retrieval with No-Embed Fallback
`SemanticRetriever` MUST run per-collection same-ID Reciprocal Rank Fusion (RRF) with explicit slot quotas per asset type (metrics by `metric_id`, terms by `term_id`, few-shots by `fewshot_id`, and tables by `table_id` projecting `table`/`column` vector hits, `pg_trgm` lexical hits, and `value_anchors` owning-table hits onto the same `table_id` space), return matched `value_anchors` in a dedicated literal-filter slot, deterministically expand `routes[]` tables, active `business_rules`, and overlapping `semantic_events`, and emit ready-to-use `TableGuardrailSpec` objects for Layer 2. When `Embed` is unconfigured and total catalog tables are `<= 50`, it MUST attach a compact `catalog_directory`.

#### Scenario: Value anchor resolves concrete literal to physical table and column
- **WHEN** a user asks about a specific stored literal (e.g. a country code or campaign identifier)
- **THEN** `SemanticRetriever` matches `value_anchors` and returns the owning table, column, and its `TableGuardrailSpec`

#### Scenario: Retrieval degrades smoothly without Embed model
- **WHEN** `Embed` is unconfigured and the catalog has `<= 50` tables
- **THEN** `SemanticRetriever` completes via `pg_trgm` + `value_anchors` without error and includes a compact `catalog_directory`

### Requirement: Fail-Closed Answerability Pre-Check
`check_answerable` MUST extract required business entities from the user question, verify each entity against semantic tables/columns/terms/metrics plus `value_anchors` literal rescue, compute `coverage in [0.0, 1.0]`, and fail closed if entity extraction errors (never returning a fake `1.0` score).

#### Scenario: Missing business domain refuses with zero warehouse queries
- **WHEN** a user asks about entities absent from all semantic tables, metrics, terms, and `value_anchors`
- **THEN** `check_answerable` returns `answerable == False`, `coverage == 0.0`, and lists all missing entities

#### Scenario: Concrete literal entity is rescued by value_anchors
- **WHEN** a required entity is a stored dimension value rather than a schema name
- **THEN** `check_answerable` marks that entity covered via `value_anchors`

### Requirement: Dual-Layer Pure-Data Skill Registry
`SkillRegistry` MUST load generic built-in chart and analysis templates from `skills/charts/` and `skills/analysis/`, overlay active PostgreSQL `skills` rows by priority `user > department > enterprise > builtin`, and reject any skill containing executable JavaScript (`function(`, `=>`, `<script`, `javascript:`, `on*=`) or Python code (`def `, `import `, `exec(`, `eval(`, `__import__`).

#### Scenario: PG custom skill overrides built-in skill of the same key
- **WHEN** an active PG skill exists with the same `skill_key` as a built-in template
- **THEN** `SkillRegistry` returns the higher-priority PG version (`user > department > enterprise > builtin`) and falls back to built-in when deactivated

#### Scenario: Malicious script payload in skill is rejected
- **WHEN** a skill payload containing `<script>`, `function()`, or Python `import`/`eval(` is submitted or loaded
- **THEN** strict Pydantic validation rejects it with a security/validation error
