## Why

DataPilot 语义层在完成 Spec 1（存储/体检/发布）与 Spec 2（数仓同步/水位线/实库探针/漂移监测）后，已经具备完整的结构化治理能力，但尚未建立向量检索底座。为了承接后续 Spec 3-B 的「`pgvector` + 进程内 `BM25` 双路混合检索」，必须先在 PostgreSQL 17 上落地 `pgvector` `halfvec(1024)` 向量存储、统一 OpenAI 兼容 Embedding 客户端，以及随模块发布与回滚自动触发的 `content_hash` 增量刷向量机制，在保证零停机、低调用成本的同时不阻塞紧急发布与 0 秒回滚。

## What Changes

- **PostgreSQL 17 `pgvector` 底座与迁移 `0004`**：在 Alembic `0004` 中启用 `vector` 扩展（不启用 `pg_trgm`），新增单表 `semantic_embeddings`（主键/唯一键 `(domain_code, asset_type, asset_key)`，记录 `search_text`、`content_hash`、`model_name` 与 `halfvec(1024)` 向量列），建立 HNSW 余弦索引、`(model_name, content_hash)` 跨模块复用索引及 `(domain_code, asset_type)` 模块筛选索引。
- **统一 OpenAI 兼容 Embedding 客户端（`src/datapilot/llm/embedding.py`）**：定义抽象协议 `EmbeddingClient`、配置对象 `EmbeddingConfig`（读取 `DATAPILOT_EMBED_BASE_URL` / `DATAPILOT_EMBED_API_KEY` / `DATAPILOT_EMBED_MODEL` 及可选 `DATAPILOT_EMBED_DIMENSIONS` / `DATAPILOT_EMBED_BATCH_SIZE`），实现基于 `openai.AsyncOpenAI` 的薄封装 `OpenAIEmbeddingClient`（默认每批 10 条兼容阿里云百炼等限制、严格校验每条返回向量为有限浮点且维度等于 1024、失败显式抛出 `EmbeddingError`）。
- **6 类语义资产检索文本与 `content_hash` 增量同步引擎（`src/datapilot/semantic/embeddings.py`）**：
  - 仅对 `domain / table / column / metric / rule / verified_query` 6 类资产的业务语义文本做规范化拼接与 SHA-256 指纹计算；明确跳过 `value_anchor`（走精确词典匹配）、`join`（走图寻路）与 `privacy == "pii"` 隐私列；SQL 公式（`routes[].expression` / `reference_sql` / 黄金 `sql`）不进入向量文本。
  - 实现按发布包差异同步：跳过 `(model_name, content_hash)` 未变的资产（0 次 API 调用）、对变动或新增资产先查库复用其他模块已算好的同 `(model_name, content_hash)` 向量、对批次内重复指纹去重后再调 Embedding 模型，并在单次短事务内 UPSERT 变动行与清理已移除资产旧行。
  - 支持强制全量重算（单模块或全库所有当前生效发布模块），应对更换 Embedding 模型场景。
- **发布/回滚事务外自动增量刷向量与降级保护（`src/datapilot/semantic/store.py`）**：
  - `SemanticAssetStore` 接收可选 `embedder: EmbeddingClient | None = None`；`publish()` / `rollback()` 仍先在数据库事务内秒级完成快照写入与指针切换，事务提交后再执行增量刷向量。
  - 未配置 `embedder` 时显式记录 `status="skipped"`；外部 Embedding 接口报错或超时时不阻断发布/回滚，捕获显式 `EmbeddingError` 并回报 `status="failed"` 与错误摘要，管理员随时可幂等补刷。
  - 新增显式同步方法 `sync_embeddings(domain_code)` 与 `rebuild_embeddings(domain_code=None)`。
- **本地治理 CLI 扩展（`src/datapilot/semantic/cli.py`）**：新增 `sync-embeddings` 与 `rebuild-embeddings` 子命令；现有 `publish` / `rollback` 命令在环境变量配置了 Embedding 服务时自动增量刷向量并打印同步摘要（含失败告警提示）。
- **测试覆盖**：新增基于本地 PostgreSQL 17 + Fake 1024 维客户端的完整离线单元测试，以及 1 条可选的实网联调用例（`@pytest.mark.integration`）。
- **本变更明确不做**：在线混合检索（`pgvector + BM25` RRF）、报表模块锁定与冲突反问、编码词典匹配、局部 Join 图寻路及权限裁剪（全部归入后续 **Spec 3-B**）。

## Capabilities

### New Capabilities
- `semantic-embeddings-sync`: PostgreSQL 17 `halfvec(1024)` 向量索引表、OpenAI 兼容 Embedding 客户端、6 类资产 `content_hash` 增量刷向量与全量重建，以及 `publish`/`rollback` 事务外自动同步与故障降级回报。

### Modified Capabilities
- `semantic-governance-tools`: 扩展本地语义治理 CLI，新增 `sync-embeddings`、`rebuild-embeddings` 子命令，并在 `publish`/`rollback` 中集成可选自动刷向量摘要输出。

## Impact

- **依赖变更（`pyproject.toml` / `uv.lock`，`risk:red`）**：新增 `pgvector` 与 `openai`。
- **数据库迁移（`src/datapilot/db/`，`risk:red`）**：新增 Alembic `0004` 迁移与 `semantic_embeddings` 表定义；同步更新 `tests/conftest.py` 清理表清单。
- **后端模块**：新增 `src/datapilot/llm/embedding.py`、`src/datapilot/semantic/embeddings.py`；小幅扩展 `src/datapilot/semantic/store.py` 与 `src/datapilot/semantic/cli.py`（保持对已有 144 个单测 100% 向后兼容）。
- **外部配置与安全**：新增可选环境变量 `DATAPILOT_EMBED_BASE_URL`、`DATAPILOT_EMBED_API_KEY`、`DATAPILOT_EMBED_MODEL`、`DATAPILOT_EMBED_DIMENSIONS`、`DATAPILOT_EMBED_BATCH_SIZE`；严禁硬编码 API Key 或在日志/CLI 输出中打印密钥。
