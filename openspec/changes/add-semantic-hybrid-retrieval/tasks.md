## 1. Zero-Dependency BM25, RRF & Value Anchor Matcher

- [x] 1.1 Implement mixed Chinese (1-gram + 2-gram) and English identifier (snake_case/camelCase/full-token) tokenizer, pure Python `BM25Index` (Okapi `k1=1.5, b=0.75`), and `rrf_fuse` (`k=60`) in `src/datapilot/semantic/bm25.py`.
- [x] 1.2 Implement normalized exact `ValueAnchor` dictionary matcher (`<1ms`, no `pg_trgm`) and stdlib `difflib` spelling suggestion helper in `src/datapilot/semantic/bm25.py`.

## 2. In-Memory Local Join Graph

- [x] 2.1 Implement pure offline `LocalJoinGraph` in `src/datapilot/semantic/join_graph.py` with undirected connectivity traversal while preserving original directed `JoinAsset` fields (`left_table_ref`, `right_table_ref`, `on`, `extra_condition`, `cardinality`, `note`): bidirectional 2-hop edge expansion from matched tables, automatic `<= 5`-hop shortest simple path fallback for disconnected matched table pairs, and paginated `find_paths(from_table, to_table, max_hops=5, max_paths=5, offset=0)` with `has_more`.

## 3. Online Adaptive Retriever & Book-Flipping API

- [x] 3.1 Implement retrieval contracts (`AccessScope`, `VisibilityWhitelist`, `BlockedAssetNotice`, `TableCatalogItem`, `MetricCatalogItem`, `SmallModuleCatalog`, `MatchedValueAnchor`, `TableDetailView`, `JoinPathView`, `JoinPathsResult`, `DomainCandidate`, `RetrievalConfig`, `RetrievalResult`) and immutable `(domain_code, release_id)` LRU-cached `BM25Index` builder in `src/datapilot/semantic/retriever.py`.
- [x] 3.2 Implement `SemanticRetriever` in `src/datapilot/semantic/retriever.py` with permission-first single-domain locking & ambiguity clarification (`1.35x` clear lead threshold), `pgvector` (`SET LOCAL hnsw.iterative_scan = relaxed_order`) + BM25 hybrid retrieval with automatic fail-open `bm25_only` degradation, per-type Top-K funnel (`8/6/5/3`) + deterministic dependency/rule/watermark closure, adaptive small-module catalog (`<= 25` tables), `semantic_drift_issues` `blocked_assets` isolation, Gate-1 PII/confidential/table pruning & `visibility_whitelist`, plus book-flipping methods `expand_table` and `find_join_paths`.

## 4. Local CLI & Verification

- [x] 4.1 Extend `src/datapilot/semantic/cli.py` with `retrieve`, `expand-table`, and `join-paths` read-only debugging subcommands (using optional env-configured `OpenAIEmbeddingClient` when available, gracefully degrading to BM25-only when unconfigured, and closing clients cleanly in `finally`).
- [x] 4.2 Add comprehensive offline unit and PostgreSQL 17 tests in `tests/unit/test_semantic_retriever.py` covering tokenization/BM25/RRF/value-anchor matching & spelling suggestions, 2-hop & `<= 5`-hop paginated join graph routing, module locking & conflict clarification, hybrid vs `bm25_only` degradation, per-type quota & composite dependency closure, small vs large module catalog, `blocked_assets` drift isolation, `AccessScope` PII/confidential/table pruning & `visibility_whitelist`, `expand_table`/`find_join_paths`, and CLI subcommands.
- [x] 4.3 Run `uv run python scripts/verify.py` (`ruff check`, `ruff format --check`, `mypy`, offline `pytest` with coverage) and ensure all checks pass cleanly.
