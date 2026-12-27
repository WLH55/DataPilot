## Context

Spec 1/2/3-A 已陆续落地语义资产存储与不可变模块发布快照（`semantic_domain_releases` / `semantic_active_releases`）、数仓元数据同步与水位线（`warehouse_table_states`）、列级漂移监测（`semantic_drift_issues`）以及 `pgvector` `halfvec(1024)` 增量向量表（`semantic_embeddings`）。

Spec 3-B 在**零新表、零新第三方依赖**的基础上构建语义层在线检索与局部路网引擎，直接读取生效发布包与上述已有表，为后续 Spec 4（SQL AST 硬护栏 + 前厅翻译）与 Layer 3 Agent `retrieve_context` 工具提供稳定的上下文交付契约。

## Goals / Non-Goals

**Goals:**
- 提供零依赖纯 Python 的中英文分词器、BM25 Okapi、RRF 融合与 `ValueAnchor` 极简编码词典匹配（`src/datapilot/semantic/bm25.py`）。
- 提供纯内存局部关联路网（`src/datapilot/semantic/join_graph.py`），支持无向双向 2 跳扩边与 `<= 5` 跳最短简单路径枚举（带翻页与 `has_more` 标记），始终保留原始有向边属性。
- 提供 `SemanticRetriever`（`src/datapilot/semantic/retriever.py`），实现单模块锁定与反问、双路混合检索与自动降级 `bm25_only`、两层漏斗分桶截断（默认 8/6/5/3）+ 依赖/规则/水位线确定性补齐、小模块 `<= 25` 表一行极简目录、翻书 3 入口（`retrieve_context` / `expand_table` / `find_join_paths`）、`blocked_assets` 列级漂移隔离及关口 1 `AccessScope` 权限裁剪与 `visibility_whitelist` 输出。
- 在 `src/datapilot/semantic/cli.py` 扩展 `retrieve`、`expand-table`、`join-paths` 3 条本地调试子命令。

**Non-Goals:**
- 不引入 `jieba`、`bm25s`、`pg_trgm`、8B Reranker 或外部图数据库。
- 不在本变更中实现 SQL AST 5 道硬安检门、RLS 子查询包裹改写或前厅结果翻译（归入 **Spec 4**）。
- 不在本变更中实现 RBAC 后台数据库表、REST/SSE 路由或前端界面（归入 **Spec 4/5**）。

## Decisions

### 1. 零依赖纯 Python 中英文混合分词 + BM25 Okapi
- **选择**：英文按字母数字与下划线/驼峰边界切词（同时保留原完整标识符如 `cost_micros` 和子词 `cost`/`micros`）；中文连续串切出 2 字 bigram + 单字 unigram；标准 BM25 Okapi（`k1=1.5, b=0.75`）纯 Python 实现（约 50 行）。
- **理由**：`jieba` 通用词典不认识投放/商业数仓黑话（“买量”“微美元”“回本率”“自然量”），且需额外依赖与 ~0.5s 词典冷启动；中文 1~2 字切词 + 英文标识符切词在数千条短语义资产上耗时 `< 1ms`，与 `pgvector` 语义检索天然互补。
- **替代方案**：引入 `jieba` 或 `bm25s` 会引入额外依赖甚至 `numpy`/`scipy`，在单模块数十至数千条短资产规模下收益不抵运维成本。

### 2. `pgvector` 开启 `hnsw.iterative_scan` 与在线自动降级 `bm25_only`
- **选择**：在 PG 只读短事务内先执行 `SET LOCAL hnsw.iterative_scan = relaxed_order`，再带 `WHERE domain_code = :d AND model_name = :m` 执行 `embedding <=> :query_vec` Top-N 查询；若未传 `embedder`、问句嵌入报 `EmbeddingError`、PG 向量查询报 `SQLAlchemyError` 或该模块在当前 `model_name` 下无向量行，立即无感降级为纯 BM25，在结果中显式返回 `retrieval_mode="bm25_only"` 与可读 `warnings`。
- **理由**：`pgvector >= 0.8`（`pgvector/pgvector:pg17` 内置）的 `hnsw.iterative_scan = relaxed_order` 彻底解决 HNSW 后置过滤（按 `domain_code` 过滤）在多模块场景下返回条数不足的问题；fail-open 降级保证外部模型抖动时在线问数 0 停机。

### 3. 单模块锁定算法（权限先行 + 精确点名 + `1.35x` 显著领先门槛）
- **选择**：未传 `domain_code` 时，先按 `AccessScope` 过滤掉完全无权的模块；若仅剩 1 个直接锁定；其次检测问句是否精确命中模块 `name`/`code`/`synonyms`（命中 1 个直锁、命中 `>= 2` 个直接反问）；最后在所有有权模块上跑混合打分（每模块取其最高 2 条资产得分与模块自身得分的加权汇总），仅当第 1 名 `> 0` 且 `top1 >= 1.35 * top2`（或 `top2 == 0`）时自动锁定，否则返回 `status="needs_clarification"` 与候选清单。
- **理由**：彻底杜绝跨模块拼表幻觉，同时让包含明显特征词（如“视频素材点击率”）的问句无需反复确认。

### 4. 两层漏斗分桶截断 + 确定性闭包补齐 + 小模块 `catalog`
- **选择**：单路宽召回 `candidate_pool = 30` → RRF（`k=60`）融合 → 按类型分桶输出（默认 `metrics=8, tables=6, rules=5, verified_queries=3`，其中黄金案例若 BM25 未命中且向量余弦相似度 `< 0.35` 不硬凑）；随后按固定闭包规则补齐：单表指标全量有权 `routes[]`、复合指标递归子指标（防环）与依赖表、命中表/指标硬绑定规则、水位线（`warehouse_table_states`）与时间属性。有权表数 `<= 25` 时附带 `catalog(tables, metrics)` 一行摘要。
- **理由**：防止上千物理字段挤掉官方指标/规则/案例，同时避免“给了指标却截丢底层表或排坑规则”的致命缺口。

### 5. 无向连通局部路网 + 保留原始有向边语义
- **选择**：图搜索时把合法 `JoinAsset` 视作无向邻接边（确保命中右表或中间表时双向 2 跳和 ≤5 跳最短路径都能连通），但输出的每条 `JoinAsset` 原样保持 `left_table_ref -> right_table_ref` 与 `cardinality`；多表 2 跳未连通时用分层 BFS 枚举长度 `<= 5` 的简单无环路径，按跳数升序与稳定键排序分页返回（默认 `max_paths=5`，多于上限时 `has_more=True`）。
- **理由**：既保证 5 表雪花链与星型共享维表都能顺利连通，又不破坏 `many_to_one` 的防扇出方向语义。

### 6. 列级漂移隔离与关口 1 `AccessScope` 白名单
- **选择**：查询 `semantic_drift_issues`（`status='incompatible'`，按本模块 `domain_code` + 本模块快照涉及全局边精确过滤，复用 Spec 2-B 隔离口径），将受损的指标、关联边、黄金案例移入 `blocked_assets` 并从可用区/目录/路网移除；`AccessScope` 在检索打分与目录生成前先行裁剪无权表与无权列（`pii` 永远剥离、`confidential` 默认剥离），最后由本轮可见表及其允许列生成确定性 `visibility_whitelist`。
- **理由**：让 AI 明确看到“某官方指标已漂移阻断，请诚实拒答”而非误以为未登记去瞎猜公式，并为 Spec 4 护栏提供开箱即用的白名单契约。

## Risks / Trade-offs

- **[Risk] 某些旧版本 `pgvector` 实例可能不支持 `SET LOCAL hnsw.iterative_scan`** → **Mitigation**: `pgvector/pgvector:pg17`（本地与 CI 均用最新镜像）原生支持 `0.8+` 的 `hnsw.iterative_scan`；在代码里若检测 PG 版本/参数不支持可优雅回退到标准向量查询并记录 warning，不影响功能。
- **[Risk] 纯 Python BM25 对超大模块（如 3,000 表 × 20 列 = 60,000 文档）每次请求现建倒排索引的耗时** → **Mitigation**: 进程内按 `(domain_code, release_id)` 缓存编译好的纯只读 `BM25Index`（LRU 上限例如 32 个模块，因发布快照 100% 不可变，**零缓存失效问题**！），一次构建后每次检索耗时 `< 2ms`！
- **[Risk] 权限裁剪导致复合指标的某个依赖表无权访问** → **Mitigation**: 若复合指标的 `depends_on_tables` 或其递归依赖子指标的全部路线均落在无权表中，则整条复合指标一起裁剪不暴露，避免 AI 看到无法合法执行的参考 SQL。

## Migration Plan

- 无需数据库迁移、无需依赖安装、无需配置变更；代码合并后现有治理与向量同步功能零影响，直接解锁在线混合检索与 CLI 调试命令。

## Open Questions

- 无阻塞性未决问题。后续 Spec 4 将直接消费本变更输出的 `visibility_whitelist` 与 `blocked_assets` 构建 SQL AST 硬护栏。
