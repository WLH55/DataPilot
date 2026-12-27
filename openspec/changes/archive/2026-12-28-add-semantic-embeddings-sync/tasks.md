## 1. Dependencies & PostgreSQL pgvector Schema

- [x] 1.1 Add `pgvector` and `openai` to `pyproject.toml`, refresh `uv.lock`, and verify `uv sync --locked` passes cleanly.
- [x] 1.2 Define `semantic_embeddings` (`HALFVEC(1024)`, CHECK on 6 asset types, unique `(domain_code, asset_type, asset_key)`, HNSW cosine index, `(model_name, content_hash)` index, `(domain_code, asset_type)` index) in `src/datapilot/db/tables.py`, add Alembic migration `0004` (`CREATE EXTENSION IF NOT EXISTS vector`, safe `downgrade` dropping only the table), update `tests/conftest.py` `TRUNCATE` list, and verify `0004 -> 0003 -> 0004` round-trip migration on PostgreSQL 17.

## 2. OpenAI-Compatible Embedding Client

- [x] 2.1 Implement `EmbeddingError`, `EmbeddingConfig` (`from_env(required=...)` reading `DATAPILOT_EMBED_*`), `EmbeddingClient` protocol, and `OpenAIEmbeddingClient` (default `batch_size=10`, optional `dimensions` pass-through, strict 1024-dim / finite float16 / non-zero validation, key-safe error messages, `aclose()`) in `src/datapilot/llm/embedding.py` and re-export from `src/datapilot/llm/__init__.py`.

## 3. Canonical Search Text, Content Hash & Incremental Sync Engine

- [x] 3.1 Implement pure offline 6-asset search text normalization and SHA-256 `content_hash` extraction in `src/datapilot/semantic/embeddings.py` (covering `domain/table/column/metric/rule/verified_query`, excluding `value_anchor`, `join`, `privacy=='pii'` columns, and SQL formulas).
- [x] 3.2 Implement `EmbeddingSyncResult`, `sync_domain_embeddings` (fingerprint skip, cross-domain `(model_name, content_hash)` vector reuse, in-batch deduplication, external HTTP outside DB transaction, short-tx atomic UPSERT + orphan deletion + `expected_release_id` stale-write guard), and `rebuild_all_embeddings` in `src/datapilot/semantic/embeddings.py`.

## 4. Store Lifecycle Hook & Local CLI

- [x] 4.1 Wire optional `embedder: EmbeddingClient | None = None` into `SemanticAssetStore` (`src/datapilot/semantic/store.py`) and `WarehouseSyncStore` (`src/datapilot/semantic/warehouse_store.py`), attach `embedding_sync: EmbeddingSyncResult | None = None` on `ReleaseSnapshot`, trigger post-commit fail-open incremental sync in `publish()` and `rollback()`, and add `sync_embeddings()` and `rebuild_embeddings()` methods.
- [x] 4.2 Extend `src/datapilot/semantic/cli.py` with `sync-embeddings` and `rebuild-embeddings` subcommands, integrate optional env-configured `OpenAIEmbeddingClient` (properly closed in `finally`) into `publish` and `rollback` with clear sync summaries and failure warnings, and verify API key is never printed.

## 5. Verification & Integration Tests

- [x] 5.1 Add comprehensive offline unit & PostgreSQL 17 tests in `tests/unit/test_semantic_embeddings.py` (client config/batching/validation/error wrapping, 6-asset text & hash stability, SQL-only edit 0-call skip, cross-domain reuse, PII exclusion/removal, rollback isolation, stale release guard, fail-open publish/rollback, full rebuild on model switch, HNSW cosine query smoke, and CLI commands) plus optional `@pytest.mark.integration` live test in `tests/integration/test_embedding_live.py`.
- [x] 5.2 Run `uv run python scripts/verify.py` (ruff, format, mypy, offline pytest with coverage) and complete independent red-tier subagent review (since `pyproject.toml` and `src/datapilot/db/` are `risk:red`), resolving any findings before completion.
