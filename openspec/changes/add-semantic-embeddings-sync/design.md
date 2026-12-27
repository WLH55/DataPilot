## Context

DataPilot 语义层已完成 Spec 1（8 种资产契约、`semantic_assets` / `semantic_domain_releases` / `semantic_active_releases`、4 项静态体检、影响面与 YAML 增量导入导出）以及 Spec 2-A / 2-B（只读数仓数据源加密、元数据预览同步、水位线探测、实库 Join 探针、1 天冒烟与列级结构漂移监测）。

本地与 GitHub CI 均运行 `pgvector/pgvector:pg17` 容器镜像，目前 `src/datapilot/llm/` 为空包，`pyproject.toml` 尚未引入 `pgvector` 或 `openai`。为支撑后续 Spec 3-B（`pgvector` + 进程内 `BM25` 双路混合检索与局部 Join 路网），Spec 3-A 率先落地向量存储底座、Embedding 客户端与增量刷新链路。

## Goals / Non-Goals

**Goals:**
- 在 PostgreSQL 17 上启用 `vector` 扩展并建立 `semantic_embeddings` 表（`HALFVEC(1024)` + HNSW 余弦索引），不启用 `pg_trgm`。
- 提供薄而严格的 `EmbeddingClient` 协议与 `OpenAIEmbeddingClient`（统一兼容通义千问 DashScope、硅基流动 `bge-m3`、OpenAI、内网 vLLM/Ollama）。
- 实现 6 类资产检索文本规范化拼接与 SHA-256 `content_hash` 指纹计算，跳过 `value_anchor`、`join`、`pii` 列与所有 SQL 公式。
- 实现按模块粒度隔离的增量刷向量引擎（同模型+同指纹跨模块自动复用、批内去重、事务外调外部 API、短事务原子写回与并发版本防覆盖），并接入 `publish()` / `rollback()` 事务后钩子（未配模型跳过、接口故障不阻断发布且显式回报失败）。
- 提供全量重建（`rebuild_embeddings`）与本地 CLI 入口（`sync-embeddings`、`rebuild-embeddings`）。

**Non-Goals:**
- 不实现在线混合检索（`pgvector + BM25` RRF）、报表模块锁定与冲突反问、编码词典匹配、局部 Join 图寻路、或权限视野裁剪（全部留在 **Spec 3-B**）。
- 不引入重型 `langchain` 封装、独立向量库（Milvus/Qdrant）或后台消息队列。
- 不实现完整的四角色 `ModelRouter`（`Reasoning`/`Fast`/`Judge` 待进入 Layer 3 Agent 实现时再按需补齐）。

## Decisions

### 1. 向量列锁定 `halfvec(1024)` + HNSW 余弦索引
- **选择**：`semantic_embeddings.embedding` 使用 `pgvector.sqlalchemy.HALFVEC(1024)`，建 `USING hnsw (embedding halfvec_cosine_ops)` 索引，同时存 `model_name TEXT NOT NULL`。
- **理由**：`halfvec` 比 `vector` 省 50% 内存与磁盘；1024 维是通义 `text-embedding-v3/v4`、`BAAI/bge-m3`、`Qwen3-Embedding` 与 OpenAI `text-embedding-3-*`（MRL `dimensions=1024`）的共同最大公约数；`pgvector` HNSW 索引要求固定维度。更换同维新模型时直接执行 `rebuild-embeddings` 即可在线覆盖，无需改表或重建索引。
- **替代方案**：`halfvec(1536)` 会把原生 1024 维的 `bge-m3` 排除在外；无固定维度列无法建 HNSW 索引，未来 3,000+ 张表规模下退化为全表扫描。

### 2. 6 类资产检索文本模板与排除边界
- **纳入**：`domain`（`name / code / synonyms / description`）、`table`（`name / table_fqn / synonyms / grain / description`）、`column`（非 `pii`：`name / column_name / synonyms / description`）、`metric`（`name / code / synonyms / description`，复合指标追加 `algorithm`）、`rule`（`name / code / synonyms / description`）、`verified_query`（`question / note`）。
- **排除**：
  - `value_anchor`：短编码/俗称走 `< 1ms` 归一化精确词典匹配，向量化反而容易误伤近形词；
  - `join`：由命中表出发在进程内存图寻路拉出，不靠自然语言直接检索；
  - `privacy == "pii"` 列：直接跳过不进向量表，从源头杜绝被语义搜出；
  - 所有 SQL 表达式/查询（`routes[].expression`、`reference_sql`、`verified_query.sql`、`sql_condition` 等）：避免 SQL 关键字稀释中文语义纯度，命中身份证后直接从生效发布包取最新 SQL，且改 SQL 公式时 0 次模型重算。

### 3. 单表按 `(domain_code, asset_type, asset_key)` 独立存 + 跨模块同指纹复用
- **选择**：每条向量行绑定 `domain_code`，唯一约束 `(domain_code, asset_type, asset_key)`，辅以 `(model_name, content_hash)` 普通索引。
- **理由**：共享字典表（如 `projects`）被多个模块引用时，不同模块可能停在不同发布版本或独立回滚；按模块独立存可 100% 避免版本互相覆盖，并让 Spec 3-B 在线查询简化为单列等值过滤 `WHERE domain_code = :d`。写入前先查库内 `(model_name, content_hash)` 已有行直接拷贝向量，避免共享表重复调 API。
- **替代方案**：表/字段全库共享 1 行会导致多模块独立发布/回滚串味；拆两张表（缓存表 + 映射表）会迫使向量查询做 JOIN，损害 HNSW 过滤效率。

### 4. `publish()` / `rollback()` 事务外增量同步与防陈旧覆盖
- **选择**：`publish()` / `rollback()` 先在原有 PG 事务内瞬间写快照并切 `active_release_id` 指针，事务提交后再执行 `sync_domain_embeddings(..., expected_release_id=snapshot.release_id)`。
- **理由**：严禁在 PG 事务持锁期间等待外部 HTTP Embedding 请求；遇到外网抖动、限流或未配置 API Key 时绝不卡死发布与 0 秒紧急回滚，而是通过 `ReleaseSnapshot.embedding_sync` 显式回报 `skipped` / `synced` / `failed`（绝不静默吞错）。写回短事务前复核 `semantic_active_releases.release_id == expected_release_id`，防止较慢的旧发布同步晚到覆盖较新发布的向量。
- **兼容性**：`SemanticAssetStore.__init__(engine, *, embedder=None)` 默认 `embedder=None`，现有 144 个单测与调用方零改动兼容。

### 5. `OpenAIEmbeddingClient` 薄封装与边界校验
- **选择**：在 `src/datapilot/llm/embedding.py` 定义 `EmbeddingClient` Protocol 与 `OpenAIEmbeddingClient`（基于 `openai.AsyncOpenAI`），配置从 `DATAPILOT_EMBED_*` 读取；默认 `batch_size = 10`（兼容阿里云百炼单批上限 10 条），仅在显式设置 `DATAPILOT_EMBED_DIMENSIONS` 时向接口传 `dimensions`（兼容不认该字段的开源/内网服务）。
- **边界校验**：严格校验返回向量数量、每条长度为 `1024`、元素全部有限且在 float16 安全范围 `[-65504, 65504]` 内、非全零向量（避免 `pgvector` 余弦距离产出 `NaN`）；所有 OpenAI SDK / 网络 / 校验异常统一包装为继承 `DataPilotError` 的 `EmbeddingError`，且不泄漏 API Key。

## Risks / Trade-offs

- **[Risk] 发布/回滚后外部 Embedding 接口临时不可用，导致该模块向量短暂滞后于生效发布包** → **Mitigation**: `ReleaseSnapshot.embedding_sync` 显式返回 `status="failed"` 与原因，CLI 明确打印黄色告警与补刷指令；管理员随时可运行幂等命令 `sync-embeddings --domain <d>` 补齐，Spec 3-B 上线后也可依靠进程内 BM25 降级兜底。
- **[Risk] `pgvector` 驱动与 SQLAlchemy `psycopg3` 异步引擎绑定 `HALFVEC` 类型存在序列化差异** → **Mitigation**: `pgvector.sqlalchemy.HALFVEC` 直接走文本格式绑定，在本地真实 `pgvector/pgvector:pg17` 上编写端到端单测覆盖 `UPSERT`、`SELECT` 复用向量（将读回的 `HalfVector` 统一转为 `list[float]`）及 `<=>` 余弦距离排序查询。
- **[Risk] `pyproject.toml` 新增依赖与 `src/datapilot/db/` 迁移触及 `risk:red` 文件** → **Mitigation**: 遵循 `AGENTS.md` 门禁，验证 `uv sync --locked`、Alembic `0004 -> 0003 -> 0004` 往返迁移、`scripts/verify.py` 全绿后，拉起独立只读子 Agent 复审边界与语义细节。

## Migration Plan

1. 更新 `pyproject.toml` 新增 `pgvector` 与 `openai` 并刷新 `uv.lock`。
2. 新增 Alembic `0004` 迁移（`down_revision = "0003"`）：执行 `CREATE EXTENSION IF NOT EXISTS vector`，创建 `semantic_embeddings` 表与 3 个索引；`downgrade()` 仅 `DROP TABLE semantic_embeddings`（保留 `vector` 扩展）。
3. 本地与 CI 测试库自动通过 `tests/conftest.py` 升级至 `head` 并把 `semantic_embeddings` 加入测试前 `TRUNCATE` 清单。
4. 现有未配置 `DATAPILOT_EMBED_*` 的环境零感知平滑升级；配置好环境变量后，可对已发布模块执行一次 `python -m datapilot.semantic rebuild-embeddings` 完成首次全量初始化。

## Open Questions

- 无阻塞性未决问题。在线混合检索时的 `hnsw.iterative_scan` 参数调优、BM25 分词选型及漂移/隐私过滤策略将在 **Spec 3-B** 设计阶段专项确定。
