## ADDED Requirements

### Requirement: 扫描预览与提交时的指纹漂移联动（移除孤立死函数）
系统 SHALL 保留 `compute_schema_fingerprint` 指纹比对以及只读扫描预览（`draft-preview`）中的 `new / drifted / unchanged` 分类和 `added_columns / removed_columns` 列变更提示；同时移除零调用的孤立方法 `SemanticStore.detect_schema_drift()`。当管理员通过 `draft-commit` 提交发生结构漂移（列名或类型变化）的表时，系统 MUST 在同一事务内自动将引用该表的已认证指标（`status="certified"`）标记为 `incompatible`，并在提交响应中返回受影响指标清单，引导管理员复核公式后一键重新认证。仅修改中文描述、别名等非结构信息 MUST NOT 触发指标降级。

#### Scenario: 提交结构变更表时自动标记依赖指标为需复核
- **WHEN** 管理员在扫描预览中看到某已认证表存在 `removed_columns` 或 `added_columns`（`sync_state="drifted"`），并勾选提交该表
- **THEN** `draft-commit` 将依赖该表的已认证指标更新为 `incompatible`，响应中包含受影响指标的 ID 与名称，预览弹窗展示复核提示

#### Scenario: 仅更新表描述不触发指标降级
- **WHEN** 管理员提交的表与原表 `schema_fingerprint` 完全一致
- **THEN** 依赖该表的已认证指标保持 `certified` 不变，受影响指标清单为空

## MODIFIED Requirements

### Requirement: Generic DDL Lightweight Drafter
`SemanticDrafter` MUST inspect Doris and MySQL schemas via `WarehouseAdapter` (parsing Doris `UNIQUE/AGGREGATE/DUPLICATE KEY` & `PARTITION BY` and MySQL `PRIMARY KEY`), perform circuit-broken bounded value sampling (skipping PII and high-cardinality columns, stopping after 3 consecutive timeouts), infer verified `strptime` date formats and `distinct_ratio`, compute `schema_fingerprint`, and produce `draft` catalog entries and `value_anchors` with zero hardcoded business formulas.

#### Scenario: Drafter generates draft tables and value anchors from live warehouse
- **WHEN** `SemanticDrafter` runs against a Doris or MySQL datasource
- **THEN** it produces `draft` table/column records and non-PII `value_anchors` (previewed via `draft-preview` before selective `draft-commit`) without modifying any already-`certified` business descriptions

### Requirement: Per-Collection Same-ID Hybrid Semantic Retrieval with No-Embed Fallback
`SemanticRetriever` MUST run per-collection same-ID Reciprocal Rank Fusion (RRF) with explicit slot quotas per asset type (metrics by `metric_id`, terms by `term_id`, few-shots by `fewshot_id`, and tables by `table_id` projecting `table`/`column` vector hits, `pg_trgm` lexical hits, and `value_anchors` owning-table hits onto the same `table_id` space), return matched `value_anchors` in a dedicated literal-filter slot, deterministically expand `routes[]` tables and active `business_rules`, and emit ready-to-use `TableGuardrailSpec` objects for Layer 2. When `Embed` is unconfigured and total catalog tables are `<= 50`, it MUST attach a compact `catalog_directory`.

#### Scenario: Value anchor resolves concrete literal to physical table and column
- **WHEN** a user asks about a specific stored literal (e.g. a country code or campaign identifier)
- **THEN** `SemanticRetriever` matches `value_anchors` and returns the owning table, column, and its `TableGuardrailSpec`

#### Scenario: Retrieval degrades smoothly without Embed model
- **WHEN** `Embed` is unconfigured and the catalog has `<= 50` tables
- **THEN** `SemanticRetriever` completes via `pg_trgm` + `value_anchors` without error and includes a compact `catalog_directory`

## REMOVED Requirements

### Requirement: Fail-Closed Answerability Pre-Check
**Reason**: It duplicates retrieval, runs many per-entity queries, and wrongly refuses legitimate questions.
**Migration**: Authorization stays enforced by `UserContext` filtering and guardrails; with no authorized table the model answers without SQL.

### Requirement: Dual-Layer Pure-Data Skill Registry
**Reason**: Chart templates are never read by the frontend, and analysis SOPs were only used by the removed Deep mode.
**Migration**: `semantic/skills.py`, `skills/`, and the `skills` table are deleted; reusable analysis guidance can be authored as `business_rules` in the semantic layer.
