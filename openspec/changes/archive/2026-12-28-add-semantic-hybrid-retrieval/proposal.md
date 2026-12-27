## Why

Spec 3-A 已在 PostgreSQL 17 上落地 `pgvector` `halfvec(1024)` 向量索引表与随发布/回滚自动触发的增量刷向量链路，但语义层仍缺少面向在线问数的检索引擎与局部关联寻路能力。为了在兼顾当前 30 张表与未来 3,000+ 张表规模的前提下，向强 AI 精准交付当前模块的指标口径、合法连表路线、水位线与安全视野白名单（并严格隔离漂移受损资产与无权/隐私列），现在实施 **Spec 3-B**，完成在线语义检索与局部路网闭环。

## What Changes

- **零依赖纯 Python 中英文 BM25、RRF 融合与编码词典匹配（`src/datapilot/semantic/bm25.py`）**：
  - 实现英文标识符（下划线/驼峰/数字词元）拆分与中文 1~2 字切词器，以及进程内标准 BM25 Okapi 打分器，无需引入 `jieba`、`bm25s` 或 `pg_trgm`。
  - 实现无参 RRF（Reciprocal Rank Fusion，`k=60`）双路排名融合。
  - 实现 `ValueAnchor` 极简编码词典的归一化精确匹配（`< 1ms`，如 `美区 → country_code = 'US'`）以及 `difflib` 近似拼写建议工具。
- **内存局部关联路网（`src/datapilot/semantic/join_graph.py`）**：
  - 基于已发布快照的合法 `JoinAsset`（已剔除无权表与标红 `incompatible` 漂移边）构建内存邻接图。
  - 支持以命中表集合为起点的无向双向 2 跳局部边扩充；当多个命中表在 2 跳内尚未连通时，自动放宽至 `<= 5` 跳，按跳数升序默认返回最多 5 条最短候选路径（含每条边中文 `note` 与 `has_more` 翻页标记），并始终原样保留每条边存储时的有向 `left_table_ref -> right_table_ref` 与 `cardinality` 语义。
- **在线自适应检索编排器与翻书权（`src/datapilot/semantic/retriever.py`）**：
  - **单模块锁定与冲突反问**：前端显式传入 `domain_code` 时直锁；未传时先按权限剔除无权模块，问句精确命中唯一模块名/同义词时直锁，否则按跨模块混合打分——仅当第 1 名显著领先第 2 名（`>= 1.35x`）或全库仅 1 个有权模块时自动锁定，撞车或均未命中时返回 `status="needs_clarification"` 与候选清单反问，绝不瞎猜。
  - **双路混合检索与故障自动降级**：在模块内并行跑 `pgvector` 余弦检索（事务内设 `SET LOCAL hnsw.iterative_scan = relaxed_order` 防模块过滤漏召回）+ 进程内 BM25 做 RRF 融合；当未配模型、外部接口超时或库内仅有旧模型向量时自动无感降级为纯 BM25，显式返回 `retrieval_mode="bm25_only"` 与告警原因。
  - **两层漏斗分桶截断 + 确定性补齐**：单路宽召回（默认各 30 条）→ 按类型分桶输出 Top-K（默认指标 8 / 表 6 / 规则 5 / 黄金案例 3，避免大量列挤掉官方指标与规则）→ 确定性补齐单表指标全部 `routes[]`、复合指标递归依赖表与子指标/参考 SQL、命中表/指标硬绑定排坑规则、水位线（`warehouse_table_states.watermark_date`）与时间元数据。
  - **规模自适应披露 + AI 翻书权 3 入口**：表数 `<= 25` 的小模块附带全量一行极简目录 `catalog`（仅 `tables` 与 `metrics`，不含字段和 SQL）；大模块关闭目录；对外提供 `retrieve_context`、`expand_table` 与 `find_join_paths` 三个翻书入口。
  - **漂移隔离与关口 1 权限/隐私白名单**：读取 `semantic_drift_issues` 将 `incompatible` 漂移资产从可用区与目录中移除并单列进 `blocked_assets` 阻断区；支持可选 `AccessScope` 提前裁剪无权表及 `pii`/`confidential` 列（`pii` 任何时候无条件剔除），输出结构化 `visibility_whitelist` 直接供后续 Spec 4 AST 硬护栏使用。
- **本地 CLI 调试入口扩展（`src/datapilot/semantic/cli.py`）**：新增 `retrieve`、`expand-table`、`join-paths` 3 条只读联调子命令，便于本地直接验证混合检索、反问、漂移阻断与多跳选路效果。
- **离线单元测试（`tests/unit/test_semantic_retriever.py`）**：全覆盖纯 Python 分词/BM25/RRF/编码词典/图寻路与基于真实 PostgreSQL 17 的端到端混合检索、降级、锁定反问、漂移阻断、权限裁剪、大小模块披露、翻书权及 CLI 子命令。
- **本变更明确不做**：SQL 生成后 `sqlglot` AST 5 道硬安检门与 RLS 子查询改写、前厅结果中文翻译器（归入 **Spec 4**）；REST/SSE API 与前端治理界面（归入 **Spec 5**）；不新增数据库表或第三方依赖。

## Capabilities

### New Capabilities
- `semantic-hybrid-retrieval`: 单报表模块锁定与冲突反问、零依赖中英文 BM25 + `pgvector` 双路 RRF 混合检索与降级、极简编码字典匹配、两级规模自适应披露与翻书权（`retrieve_context` / `expand_table` / `find_join_paths`）、双向 2 跳 + ≤5 跳局部 Join 路网、漂移资产 `blocked_assets` 隔离及关口 1 权限/隐私视野白名单。

### Modified Capabilities
- `semantic-governance-tools`: 扩展本地语义治理 CLI，新增 `retrieve`、`expand-table`、`join-paths` 3 条只读检索与寻路调试子命令。

## Impact

- **零新依赖、零数据库迁移**：不改动 `pyproject.toml`、`uv.lock` 或 `src/datapilot/db/`，不触及 `risk:red` 文件。
- **后端模块**：在 `src/datapilot/semantic/` 新增 `bm25.py`、`join_graph.py`、`retriever.py` 并小幅扩展 `cli.py`；复用 Spec 1/2/3-A 既有表与 `EmbeddingClient` 协议。
- **与上下游接口对齐**：直接消费 Spec 2-A 水位线、Spec 2-B 漂移表与 Spec 3-A 向量表，同时通过 `visibility_whitelist` 与 `blocked_assets` 契约无缝衔接 Spec 4 护栏与未来 Layer 3 Agent `retrieve_context` 工具。
