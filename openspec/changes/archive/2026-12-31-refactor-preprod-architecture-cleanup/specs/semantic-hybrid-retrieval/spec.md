# Spec Delta

## REMOVED Requirements

### Requirement: Zero-dependency Chinese/English BM25, RRF fusion, and static value anchor matching
**Reason**: Unused `bm25.suggest_value_anchors` has been superseded by `translator.py`'s `build_empty_result_suggestions`; replace with a clean exact-matching BM25/RRF requirement without duplicate spelling-suggestion code.
**Migration**: Use `datapilot.data.guardrails.translator.build_empty_result_suggestions` for empty-result spelling suggestions.

### Requirement: Drift isolation (blocked_assets) and Gate-1 AccessScope privacy/visibility whitelist
**Reason**: `VisibilityWhitelist` has zero production consumers because `GuardrailContext` reads `TableDetailView` directly; remove redundant `VisibilityWhitelist` contract.
**Migration**: Read authorized tables and columns directly from `TableDetailView` entries returned by `retrieve_context` / `expand_table`.

## ADDED Requirements

### Requirement: Zero-dependency Chinese/English BM25, RRF fusion, and exact value anchor matching
系统 SHALL 在纯 Python 中提供零第三方依赖的进程内中英文分词器、BM25 Okapi 检索引擎、RRF 融合排序以及 `ValueAnchor` 极简编码词典精确匹配工具：
- **中英文混合分词**：对英文标识符同时保留完整 token 并按非字母数字、下划线与驼峰边界拆分；对连续中文片段产出 2 字词组与单字 token；全部 token 统一转小写；
- **BM25 Okapi 与 RRF 融合**：支持在当前模块候选文本上计算标准 BM25 Okapi 分数并按分数降序返回 Top-N；支持对向量排名列表与 BM25 排名列表执行无参 RRF（默认 $k=60$）融合排序；
- **极简编码字典精确匹配**：将问句及候选 `ValueAnchor.label` / `synonyms` 做转小写去空白归一化后执行精确匹配（不依赖 `pg_trgm`）；空结果拼写建议统一归口于 `translator.py`，不在 `bm25.py` 中重复保留 `suggest_value_anchors`。

#### Scenario: 英文下划线标识符与中文业务黑话均精准命中 BM25
- **WHEN** 文档集包含“广告原始花费 | cost_micros”与“自然量 | organic”，分别以 `"cost_micros 怎么换算"` 与 `"昨天的买量自然量"` 查询 BM25
- **THEN** 对应文档均排在第 1 位返回

#### Scenario: RRF 融合综合两路排名并保底单路极强命中
- **WHEN** 资产 A 在向量榜排第 1 且在 BM25 榜排第 2，资产 B 仅在 BM25 榜排第 1 而未进向量榜，资产 C 仅在向量榜排第 2
- **THEN** RRF 融合后资产 A 排第 1，资产 B 排在资产 C 之前且均保留在融合结果中

#### Scenario: 编码词典归一化精确匹配命中编码值
- **WHEN** 编码字典登记了 `country_code='US'`（标签 `美国`，同义词 `美区`）与 `asset_type='2'`（标签 `视频`），问句为 `"昨天 美区 视频 花费"`
- **THEN** 精确匹配在 `< 1ms` 级别命中 `country_code='US'` 与 `asset_type='2'`

### Requirement: Drift isolation (blocked_assets) and Gate-1 AccessScope privacy pruning via TableDetailView
系统 SHALL 在所有检索与翻书返回前强制执行列级漂移隔离与关口 1 权限/隐私裁剪，并以裁剪后的 `TableDetailView` 列表作为下游 `GuardrailContext` 的唯一视野事实源（不再额外生成冗余的 `VisibilityWhitelist` 对象）：
- **列级漂移精准隔离**：读取 `semantic_drift_issues` 中本模块作用域及本模块快照涉及全局边的 `status = 'incompatible'` 告警；被标红的指标、关联边与黄金案例 MUST 从正常可用列表、`catalog` 与 Join 寻路图中移除并单列进 `blocked_assets`，同表健康指标不受株连；
- **关口 1 权限与隐私裁剪**：`privacy == 'pii'` 字段 100% 剔除；`privacy == 'confidential'` 默认剔除（仅 `can_view_confidential = true` 保留）；无权表及其衍生字段、锚点、边、路由与目录项均 100% 剔除。

#### Scenario: 列级漂移阻断受损指标但不株连同表健康指标
- **WHEN** `semantic_drift_issues` 中将 `realtime|ad_spend`（因 `cost_micros` 删除）标为 `incompatible`，同表指标 `new_users` 未受影响，提问 `"昨天广告消耗和新增用户数"`
- **THEN** `ad_spend` 不出现在 `metrics` 与 `catalog.metrics` 中，而是出现在 `blocked_assets` 并附带 `cost_micros` 漂移原因；`new_users` 照常出现在 `metrics` 中

#### Scenario: 强制剥离 PII 列并按 AccessScope 裁剪无权表
- **WHEN** 表 `ads_daily` 含 `user_phone (pii)`、`margin_secret (confidential)`、`buyer_id (masked)` 与 `cost_micros (normal)`，以默认 `AccessScope`（禁止 confidential）且仅授权 `ads_daily` 执行检索
- **THEN** 返回的 `TableDetailView.columns` 仅包含 `buyer_id` 与 `cost_micros`（不含 `user_phone` 与 `margin_secret`），未授权表绝不出现在返回详情、目录或 Join 边中，且返回结构不含冗余 `visibility_whitelist`
