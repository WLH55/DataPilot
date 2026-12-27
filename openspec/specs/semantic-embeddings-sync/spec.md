# semantic-embeddings-sync Specification

## Purpose

Provides PostgreSQL 17 `pgvector` `halfvec(1024)` semantic embedding storage, an OpenAI-compatible batched embedding client, canonical 6-asset search text and SHA-256 `content_hash` extraction, incremental cross-domain vector synchronization with fail-open publish/rollback hooks, and full rebuild for model upgrades.

## Requirements

### Requirement: PostgreSQL halfvec(1024) vector store schema
系统 SHALL 在 PostgreSQL 17 中启用 `vector` 扩展（MUST NOT 启用 `pg_trgm`），并建立单表 `semantic_embeddings` 存储各模块当前生效发布包的语义向量：
- 表 MUST 包含 `id`、`domain_code`（非空）、`asset_type`（非空，CHECK 限定于 `domain`、`table`、`column`、`metric`、`rule`、`verified_query` 6 种值）、`asset_key`（非空）、`search_text`（非空）、`content_hash`（非空 SHA-256 十六进制指纹）、`model_name`（非空）、`embedding`（`HALFVEC(1024)` 非空）与 `updated_at`；
- 表 MUST 建立唯一约束 `(domain_code, asset_type, asset_key)`，确保每个模块与自身当前生效发布包严格隔离；
- 表 MUST 建立 HNSW 余弦索引（`embedding halfvec_cosine_ops`）、`(model_name, content_hash)` 跨模块复用索引以及 `(domain_code, asset_type)` 模块筛选索引；
- 迁移降级（`downgrade`）SHALL 仅删除 `semantic_embeddings` 表而不删除共享的 `vector` 扩展。

#### Scenario: 迁移创建向量表及三类索引并支持往返降级
- **WHEN** 在 PostgreSQL 17 上执行 Alembic `upgrade head`、`downgrade 0003` 后再执行 `upgrade head`
- **THEN** `semantic_embeddings` 表及其 `halfvec(1024)` 列、唯一约束、HNSW 余弦索引与复合索引均成功创建且往返迁移无报错

#### Scenario: 拒绝写入不支持的资产类型或非法维度向量
- **WHEN** 尝试向 `semantic_embeddings` 写入 `asset_type = 'join'` 或非 1024 维向量
- **THEN** 数据库约束或类型校验拒绝写入并报错

### Requirement: OpenAI-compatible embedding client contract
系统 SHALL 在 `datapilot.llm` 中提供抽象协议 `EmbeddingClient` 与基于 OpenAI 兼容协议的实现 `OpenAIEmbeddingClient`：
- 配置 `EmbeddingConfig.from_env()` SHALL 读取环境变量 `DATAPILOT_EMBED_BASE_URL`、`DATAPILOT_EMBED_API_KEY`、`DATAPILOT_EMBED_MODEL` 以及可选 `DATAPILOT_EMBED_DIMENSIONS`、`DATAPILOT_EMBED_BATCH_SIZE`（默认 `10`）；全部核心变量均未设置时（非必填模式）返回 `None`，仅配置了部分核心变量或必填模式下缺失时 MUST 抛出 `ConfigurationError`；
- 客户端 MUST 按 `batch_size` 分批请求外部 Embedding 接口，仅在显式配置 `dimensions` 时透传该参数；
- 客户端 MUST 对外部接口返回的每条向量执行严格边界校验：返回条数与输入一致、每条长度等于 `1024`、所有元素均为处于 IEEE-754 float16 范围内的有限浮点且非全零向量；任一校验失败或网络/接口异常 MUST 抛出 `EmbeddingError`，且错误信息 MUST NOT 包含 API Key 明文。

#### Scenario: 未配置与半配置环境变量的处理区分
- **WHEN** 全部 Embedding 环境变量均未设置时调用 `from_env(required=False)`，以及仅设置 `DATAPILOT_EMBED_BASE_URL` 而遗漏 `DATAPILOT_EMBED_MODEL` 时调用 `from_env(required=False)`
- **THEN** 全未设置时返回 `None`；半配置时立即抛出 `ConfigurationError` 指出缺失项

#### Scenario: 按批调用并校验返回向量维度与数值合法性
- **WHEN** 输入 25 条文本且 `batch_size = 10` 时调用 `OpenAIEmbeddingClient.embed_texts`
- **THEN** 客户端分 3 批（10、10、5）请求接口并按原顺序返回 25 条 1024 维合法向量；若外部接口返回 1536 维、含 `NaN` 或全零向量，则立即抛出 `EmbeddingError`

### Requirement: Canonical 6-asset search text and SHA-256 content_hash
系统 SHALL 提供纯离线函数，从 `ReleasePackage` 提取需向量化的 6 类资产检索文本与 SHA-256 `content_hash`：
- **纳入范围**：`domain`（`name`、`code`、`synonyms`、`description`）、`table`（`name`、`table_fqn`、`synonyms`、`grain`、`description`）、`column`（仅限 `privacy != 'pii'`；`name`、`column_name`、`synonyms`、`description`）、`metric`（`name`、`code`、`synonyms`、`description`；复合指标追加 `algorithm`）、`rule`（`name`、`code`、`synonyms`、`description`）、`verified_query`（`question`、`note`）；
- **明确排除**：`value_anchor`、`join` 与 `privacy == 'pii'` 的表字段 MUST NOT 生成向量条目；SQL 公式（`routes[].expression`、`routes[].filter`、`reference_sql`、`verified_query.sql`、`rule.sql_condition`、`table.view_sql`、`table.default_filter`）以及 `unit`、`additivity`、`conversion_hint` MUST NOT 拼入检索文本；
- 文本归一化 MUST 折叠多余空白并稳定拼接，确保仅修改 SQL 公式或无关属性时 `content_hash` 保持完全不变。

#### Scenario: 仅修改指标 SQL 公式时文字指纹不变
- **WHEN** 将某单表指标的 `routes[0].expression` 从 `SUM(cost_micros)/10000` 修改为 `SUM(cost_micros)/1000000.0`，而名称、代号、同义词与说明均未变动
- **THEN** 重新计算的 `search_text` 与 `content_hash` 与修改前完全一致

#### Scenario: 自动跳过编码字典、关联边与 PII 隐私列
- **WHEN** 对包含 `value_anchor`、`join`、普通列以及 `privacy='pii'` 列的发布包提取向量条目
- **THEN** 提取结果仅包含 6 类允许资产且不包含 `value_anchor`、`join` 与该 `pii` 列

### Requirement: Incremental per-domain vector sync with cross-domain reuse
系统 SHALL 支持针对单个模块的当前生效发布包执行增量向量同步（`sync_embeddings`）：
- 比对 `semantic_embeddings` 中该模块现有行：`(model_name, content_hash)` 一致的资产 MUST 跳过（0 次模型调用）；发布包中已移除或改为 `pii` 的资产旧行 MUST 被删除；
- 对新增或指纹/模型名发生变化的资产，系统 MUST 先查询 `semantic_embeddings` 中是否已有任意模块存下的同 `(model_name, content_hash)` 向量，命中则直接拷贝复用（0 次模型调用）；
- 对剩余未命中缓存的新文本，系统 MUST 先按 `content_hash` 去重后再批量调用 `EmbeddingClient`，最后在单次短事务内原子写入变更行并删除过期行（绝不在持锁数据库事务内等待外部 HTTP 请求）；
- 若传入 `expected_release_id` 且写回前模块生效指针已切换为更新版本，系统 MUST 放弃覆盖写入以防旧快照覆盖新向量。

#### Scenario: 仅修改 SQL 公式发布新版本时触发 0 次模型调用
- **WHEN** 模块 `realtime` 发布 `v1` 并完成刷向量后，仅修改 `ad_spend` 的 SQL 公式并发布 `v2`
- **THEN** `v2` 增量刷向量跳过全部资产，外部 `EmbeddingClient` 调用次数为 `0`，原有向量保持有效

#### Scenario: 两模块共用同一字典表时自动复用已有向量
- **WHEN** `realtime` 已为共享表 `projects` 及其字段生成向量后，包含相同 `projects` 定义的 `monthly_report` 执行发布或增量刷向量
- **THEN** `monthly_report` 在 `semantic_embeddings` 中拥有独立行，但共享表与字段全部通过 `(model_name, content_hash)` 直接复用，不重复调用 `EmbeddingClient`

#### Scenario: 模块回滚或删除字段/改标 PII 时仅刷新差异并清理旧行
- **WHEN** 模块 `v2` 将某列改标为 `privacy='pii'` 并删去一条规则后发布，随后再回滚回 `v1`
- **THEN** 发布 `v2` 时删除了该 `pii` 列与已删规则的向量行且不影响其他模块；回滚回 `v1` 时自动补齐 `v1` 对应资产向量

### Requirement: Post-commit publish/rollback hook with fail-open reporting
`SemanticAssetStore` SHALL 支持通过可选参数 `embedder: EmbeddingClient | None = None` 注入向量客户端，并在 `publish()` 与 `rollback()` 数据库事务提交成功后自动执行增量刷向量：
- 未注入 `embedder` 时，`publish()` 与 `rollback()` MUST 正常成功并在返回的 `ReleaseSnapshot.embedding_sync` 中显式标记 `status = 'skipped'`；
- 注入 `embedder` 且同步成功时，MUST 返回 `status = 'synced'` 及具体计数（新增嵌入、跨模块复用、指纹跳过、清理删除）；
- 注入 `embedder` 但外部接口抛出 `EmbeddingError` 时，`publish()` 与 `rollback()` MUST NOT 回滚已生效的发布快照与指针切换，而是在 `ReleaseSnapshot.embedding_sync` 中显式返回 `status = 'failed'` 与错误原因，管理员后续调用 `sync_embeddings` 可幂等补齐。

#### Scenario: 未配置 Embedding 客户端时发布与回滚不受影响
- **WHEN** 使用默认 `SemanticAssetStore(engine)`（未传 `embedder`）执行 `publish` 与 `rollback`
- **THEN** 发布与回滚均正常成功，`snapshot.embedding_sync.status` 为 `'skipped'`

#### Scenario: Embedding 接口故障时不阻断紧急回滚并显式返回失败摘要
- **WHEN** `embedder.embed_texts` 抛出 `EmbeddingError` 超时异常时执行 `publish` 或 `rollback`
- **THEN** 模块生效指针成功切换，返回快照的 `embedding_sync.status` 为 `'failed'` 且包含可读错误摘要；接口恢复后执行 `sync_embeddings` 可补齐缺失向量

### Requirement: Full embedding rebuild for model switches
系统 SHALL 提供 `rebuild_embeddings(domain_code=None)` 强制全量重算能力：
- 指定 `domain_code` 时，若该模块从未发布 MUST 抛出 `NotFoundError`；否则忽略库内历史 `content_hash` 缓存，使用当前 `embedder.model_name` 对该模块当前生效发布包全部 6 类有效资产重新计算并覆盖写入向量；
- 不指定 `domain_code` 时，SHALL 遍历全部已发布模块执行全量重算，并清理不再对应任何生效模块的孤立向量行；
- 更换同维度（1024 维）新 `model_name` 后执行 `rebuild_embeddings`，无需修改表结构即可将全库向量原子替换为新模型向量。

#### Scenario: 更换同维新模型执行全量重建替换全部旧向量
- **WHEN** 模块先后使用 `model-a` 刷完向量后，切换为 `model-b` 执行 `rebuild_embeddings()`
- **THEN** 所有生效模块资产均使用 `model-b` 重新嵌入并覆盖写入，库内不再残留 `model-a` 向量行
