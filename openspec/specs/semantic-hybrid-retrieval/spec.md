# semantic-hybrid-retrieval Specification

## Purpose

Provides single-domain locking and ambiguity clarification, fail-open hybrid pgvector + zero-dependency Chinese/English BM25 RRF retrieval, static value anchor matching, per-type Top-K funneling with deterministic dependency closure and adaptive two-level disclosure, bidirectional 2-hop / <=5-hop local join graph routing, and Gate-1 AccessScope privacy and drift isolation.

## Requirements

### Requirement: Zero-dependency Chinese/English BM25, RRF fusion, and static value anchor matching
系统 SHALL 在纯 Python 中提供零第三方依赖的进程内中英文分词器、BM25 Okapi 检索引擎、RRF 融合排序以及 `ValueAnchor` 极简编码词典匹配工具：
- **中英文混合分词**：对英文标识符同时保留完整 token 并按非字母数字、下划线与驼峰边界拆分（如 `cost_micros` 产出 `cost_micros`、`cost`、`micros`）；对连续中文片段产出 2 字词组与单字 token（确保无需外部词典即可命中“买量”“自然量”“回本率”等行业黑话）；全部 token 统一转小写；
- **BM25 Okapi 与 RRF 融合**：支持在当前模块候选文本上计算标准 BM25 Okapi 分数并按分数降序返回 Top-N；支持对向量排名列表与 BM25 排名列表执行无参 RRF（$\sum 1/(k + \text{rank})$，默认 $k=60$）融合排序；
- **极简编码字典匹配与拼写建议**：将问句及候选 `ValueAnchor.label` / `synonyms` 做转小写去空白归一化后执行精确匹配（不依赖 `pg_trgm`），并在无精确命中时支持基于标准库 `difflib` 对查询片段返回高相似度拼写建议。

#### Scenario: 英文下划线标识符与中文业务黑话均精准命中 BM25
- **WHEN** 文档集包含“广告原始花费 | cost_micros”与“自然量 | organic”，分别以 `"cost_micros 怎么换算"` 与 `"昨天的买量自然量"` 查询 BM25
- **THEN** 对应文档均排在第 1 位返回

#### Scenario: RRF 融合综合两路排名并保底单路极强命中
- **WHEN** 资产 A 在向量榜排第 1 且在 BM25 榜排第 2，资产 B 仅在 BM25 榜排第 1 而未进向量榜，资产 C 仅在向量榜排第 2
- **THEN** RRF 融合后资产 A 排第 1，资产 B 排在资产 C 之前且均保留在融合结果中

#### Scenario: 编码词典归一化匹配与拼写纠错建议
- **WHEN** 编码字典登记了 `country_code='US'`（标签 `美国`，同义词 `美区`）与 `asset_type='2'`（标签 `视频`），问句为 `"昨天 美区 视频 花费"`；以及当调用拼写建议检查拼错词 `"美国区"` 时
- **THEN** 精确匹配在 `< 1ms` 级别命中 `country_code='US'` 与 `asset_type='2'`，拼写建议返回相近编码候选项

### Requirement: Single-domain locking and ambiguity clarification
系统 SHALL 严格守住单报表模块强隔离原则：
- 当调用方显式传入 `domain_code` 时，若该模块不存在生效发布包 MUST 抛出 `NotFoundError`；若该模块在当前 `AccessScope` 下完全无可用表，MUST 拒绝跨模块串表并返回无权访问提示；否则直接锁定该模块执行检索；
- 当 `domain_code` 为空时，系统 SHALL 先按当前 `AccessScope` 过滤掉完全无权访问的模块，随后按以下优先级裁决：
  1. 若有权已发布模块总数为 0，返回无可用模块提示；若仅 1 个，直接锁定该模块；
  2. 若问句归一化后精确命中恰好 **1 个**有权模块的 `name`、`code` 或 `synonyms`，直接锁定该模块；若精确命中 `>= 2` 个模块（如跨模块对比问句），返回 `status = 'needs_clarification'` 与被点名候选模块列表；
  3. 否则在全部有权模块的资产上计算跨模块混合得分：仅当第 1 名有有效命中且显著领先第 2 名（默认 `top1_score >= 1.35 * top2_score`，或第 2 名得分为 0）时自动锁定；当多个模块高分接近或均未命中时，MUST 返回 `status = 'needs_clarification'` 与候选模块列表（含代号、中文名、说明与命中提示），绝不瞎猜。

#### Scenario: 问句点名模块或单模块显著领先时自动锁定
- **WHEN** 库内同时发布了 `realtime`（实时看板）与 `asset`（素材分析），用户未选模块分别提问 `"看实时看板昨天消耗"` 与 `"昨天视频素材点击率"`
- **THEN** 两次调用均返回 `status = 'ok'` 并分别精准锁定 `realtime` 与 `asset`

#### Scenario: 跨模块通用指标问句撞车时返回候选反问
- **WHEN** `realtime` 与 `monthly_report` 均发布了指标「广告消耗」，用户未选模块提问 `"昨天广告消耗是多少"`
- **THEN** 返回 `status = 'needs_clarification'`，候选列表包含 `realtime` 与 `monthly_report` 及其命中提示，不返回拼装的跨模块表结构

#### Scenario: 权限过滤先于模块反问裁决
- **WHEN** `realtime` 与 `monthly_report` 均有「广告消耗」，但当前用户的 `AccessScope` 仅允许访问 `realtime` 的表
- **THEN** 未传 `domain_code` 提问 `"昨天广告消耗"` 时直接锁定 `realtime`，绝不在候选反问中暴露无权的 `monthly_report`

### Requirement: Hybrid pgvector + BM25 retrieval with automatic fail-open degradation
模块锁定后，系统 SHALL 在当前模块生效发布包范围内执行并行双路混合检索：
- 当注入了 `EmbeddingClient` 且 `semantic_embeddings` 中存在该模块在当前 `embedder.model_name` 下的向量行时，系统 SHALL 将用户问句嵌入后在 PostgreSQL 事务内设置 `SET LOCAL hnsw.iterative_scan = relaxed_order`，按 `domain_code` 过滤执行 `halfvec(1024)` 余弦距离 Top-N 检索，并与进程内 BM25 Top-N 经 RRF 融合；返回标记 `retrieval_mode = 'hybrid'`；
- 当未注入 `EmbeddingClient`、问句嵌入触发 `EmbeddingError`、向量查询触发 `SQLAlchemyError`、或当前模块尚无匹配当前 `model_name` 的有效向量时，系统 MUST 自动无感降级为纯 BM25 检索，返回标记 `retrieval_mode = 'bm25_only'` 并在 `warnings` 中记录可读的降级原因，绝不中断在线检索。

#### Scenario: 向量就绪时执行 pgvector + BM25 双路 RRF 融合
- **WHEN** 模块已用当前模型刷好向量，提问 `"买量烧了多少钱"`（语义近义词）与 `"cost_micros 怎么算"`（精准物理列名）
- **THEN** 返回 `retrieval_mode = 'hybrid'`，分别稳定命中 `ad_spend` 与含 `cost_micros` 的表/指标

#### Scenario: 未配模型、接口超时或仅有旧模型向量时自动降级为纯 BM25
- **WHEN** 未传入 `embedder`、或 `embedder.embed_texts` 抛出 `EmbeddingError`、或向量表内仅有旧模型向量时执行 `retrieve_context`
- **THEN** 检索正常成功并返回 `retrieval_mode = 'bm25_only'` 与明确 `warnings` 原因，不抛出未捕获异常

### Requirement: Per-type Top-K funnel, deterministic dependency closure, and adaptive two-level disclosure
系统 SHALL 采用「单路宽召回 → 按资产类型分桶截断 → 依赖与必带项确定性补齐 → 按规模两级披露」的返回结构：
- **分桶名额隔离**：默认单路召回池各取 `30` 条，RRF 融合后按资产类型独立截断 Top-K（默认指标 `8`、表 `6`、规则 `5`、黄金案例 `3`；命中字段归属其所属表展示），防止大表海量字段挤占指标、规则或黄金案例名额；对相关性极低且无关键词命中的黄金案例 SHALL 不硬凑数量；
- **确定性补齐（不走 Top-K 淘汰）**：
  - 命中的单表指标 MUST 原样返回全部有权且健康的 `routes[]`（含 `dimensions` 与 `note`），交由 AI 自选路线，后端 MUST NOT 隐藏其余路线；
  - 命中的复合指标 MUST 递归拉齐所依赖的同模块子指标（遍历须防环）、所依赖的物理表、`algorithm` 与 `reference_sql`；
  - 凡被纳入本轮返回的数据表或指标，其硬绑定的业务规则（`bound_table_refs` / `bound_metric_codes`）、表级 `default_filter` / 时间属性（`timezone` / `lookback_days` / `week_start` / `partition_column`）以及 `warehouse_table_states.watermark_date` 水位线 MUST 确定性附带返回；
- **规模自适应两级披露**：当当前模块有权可见表数量 `<= 25`（可配置）时，返回体 MUST 附带 `catalog`（全模块有权且健康的 `tables` 一行摘要 `table_ref/name/grain` 与 `metrics` 一行摘要 `code/name/unit`，不含字段列表与 SQL）；当表数量 `> 25` 时，`catalog` 为 `None`，仅返回 Top-K 详情并依靠翻书权按需展开。

#### Scenario: 大量字段不会挤掉指标与规则且复合指标递归拉齐依赖
- **WHEN** 模块含 30 个名称相近的列、复合指标 `roas` 依赖单表指标 `ad_spend` 与表 `ads_daily`（该表绑定排坑规则与水位线 `2026-12-26`），提问 `"昨天广告回本率"`
- **THEN** 返回体同时包含 `roas`、确定性补齐的子指标 `ad_spend`、`ads_daily`（含水位线 `2026-12-26`）及其绑定排坑规则

#### Scenario: 小模块附带全量一行极简目录而大模块关闭目录
- **WHEN** 分别对含 4 张表的小模块与含 26 张表的大模块执行 `retrieve_context`
- **THEN** 小模块返回非空 `catalog`（列出全部 4 张表和全部健康指标的一行摘要，且不含字段列表与 SQL 公式）；大模块返回 `catalog = None`

### Requirement: Local join graph routing (bidirectional 2-hop and <=5-hop fallback) and book-flipping tools
系统 SHALL 提供纯内存局部关联路网与 3 个翻书权入口：
- **局部关联路网**：仅使用当前模块有权且未标红漂移的 `JoinAsset` 构建无向连通图（输出时每条边 MUST 原样保留存储的 `left_table_ref -> right_table_ref`、`on`、`extra_condition`、`cardinality` 与 `note`）；
  - 默认以本轮命中表集合为起点，各自向外扩展最多 **2 跳**，拉齐局部合法边集合及沿途所需桥接表；
  - 若本轮命中表集合中存在 2 跳内尚未连通的表对，系统 MUST 自动放宽至 **`<= 5` 跳**，按跳数升序对每对未连通表默认返回最多 **5 条**最短简单候选路径（无环，附每条边中文备注，若存在更多路径则标记 `has_more = true`）；
- **翻书权 3 入口**：
  1. `retrieve_context(query, *, domain_code=None, access_scope=None, ...)`：支持首轮检索与换词二次补搜；
  2. `expand_table(domain_code, table_ref, *, access_scope=None)`：按表名点名展开单张有权表的完整非 PII 字段、换算提示、编码字典、绑定规则、水位线/时间属性与 1 跳合法 Join 边（表不存在或无权时抛出 `NotFoundError` / 拒绝暴露）；
  3. `find_join_paths(domain_code, from_table, to_table, *, max_hops=5, max_paths=5, offset=0, access_scope=None)`：按需翻页查询两张有权表之间更多合法候选路径（返回路径列表与 `has_more`）。

#### Scenario: 5 表长链双向 2 跳在中间表碰头拿全路径
- **WHEN** 模块存在 5 表链 `A -> B -> C -> D -> E`，本轮同时命中 `A` 与 `E`
- **THEN** `A` 扩 2 跳（`A-B`, `B-C`）与 `E` 扩 2 跳（`E-D`, `D-C`）自然在 `C` 碰头，4 条合法边全部返回且每条边保持原始有向定义

#### Scenario: 超过 2 跳未连通时自动放宽 <=5 跳并按上限 5 条返回且支持翻页要更多
- **WHEN** 命中表 `A` 与 `F` 最短距离为 5 跳且两表之间存在 7 条长度 `<= 5` 的简单路径
- **THEN** `retrieve_context` 自动返回最短的 5 条路径并标明 `has_more = true`；随后调用 `find_join_paths(..., offset=5, max_paths=5)` 返回剩余 2 条路径且 `has_more = false`

#### Scenario: 点名展开单张未命中表获取全量字段、水位线与直连边
- **WHEN** AI 从小模块目录看到 `config_project_target_roi` 并调用 `expand_table("realtime", "doris_main:tianji_bi.config_project_target_roi")`
- **THEN** 返回该表全部非 PII 字段、水位线/时间属性、编码翻译、绑定规则及 1 跳合法 Join 边

### Requirement: Drift isolation (blocked_assets) and Gate-1 AccessScope privacy/visibility whitelist
系统 SHALL 在所有检索与翻书返回前强制执行列级漂移隔离与关口 1 权限/隐私裁剪：
- **列级漂移精准隔离**：读取 `semantic_drift_issues` 中本模块作用域及本模块快照涉及全局边的 `status = 'incompatible'` 告警；被标红的指标、关联边与黄金案例 MUST 从正常可用列表、`catalog` 与 Join 寻路图中移除，同时单列进 `blocked_assets`（携带 `asset_type`、`asset_key`、`table_ref`、`column_name`、`drift_kind`、`detail`），提醒 AI 诚实告知用户等待数仓修复；同一张表上未受该漂移列影响的其他健康指标 MUST 照常留在可用区；
- **关口 1 权限与隐私裁剪**：
  - `privacy == 'pii'` 的表字段在任何情况下 MUST 100% 剔除，绝不出现在 `tables[].columns`、`expand_table` 或 `visibility_whitelist` 中；
  - `privacy == 'confidential'` 的表字段默认剔除，仅在 `AccessScope.can_view_confidential = true` 时保留；
  - 若 `AccessScope.allowed_table_refs` 指定了允许表集合，所有无权表及其字段、编码字典、涉及无权表的关联边、依赖无权表的单表路线/复合指标与无权表目录项均 MUST 剔除（单表指标若还有其余有权路线，则仅保留有权路线）；
  - 返回体 MUST 输出确定性 `visibility_whitelist`（含本轮 `allowed_tables`、`allowed_columns_by_table` 与 `masked_columns_by_table`），供下游护栏直接校验。

#### Scenario: 列级漂移阻断受损指标但不株连同表健康指标
- **WHEN** `semantic_drift_issues` 中将 `realtime|ad_spend`（因 `cost_micros` 删除）标为 `incompatible`，同表指标 `new_users` 未受影响，提问 `"昨天广告消耗和新增用户数"`
- **THEN** `ad_spend` 不出现在 `metrics` 与 `catalog.metrics` 中，而是出现在 `blocked_assets` 并附带 `cost_micros` 漂移原因；`new_users` 照常出现在 `metrics` 中

#### Scenario: 强制剥离 PII 列并按 AccessScope 裁剪无权表与输出白名单
- **WHEN** 表 `ads_daily` 含 `user_phone (pii)`、`margin_secret (confidential)`、`buyer_id (masked)` 与 `cost_micros (normal)`，以默认 `AccessScope`（禁止 confidential）且仅授权 `ads_daily` 执行检索
- **THEN** 返回字段与 `visibility_whitelist.allowed_columns_by_table` 仅包含 `buyer_id` 与 `cost_micros`（不含 `user_phone` 与 `margin_secret`），`masked_columns_by_table` 标注 `buyer_id`，未授权表绝不出现在返回详情、目录或 Join 边中
