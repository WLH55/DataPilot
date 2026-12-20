## Context

**现状（对齐到 `2026-12-20` 最新工作区基线）**

| 区域 | 当前体量 / 状态 | 主链路真正用到的 | 主要冗余或待修复缺口 |
| --- | --- | --- | --- |
| `agent/` | 10 文件约 7.4k 行 | `retrieve_context` → `run_warehouse_sql` → `render_report_block` + ReAct 循环 | Fast/Deep 模式、大纲 HITL（约 460 行）、Self-Judge（约 420 行）、三级压缩（约 440 行）、`propose_memory`（约 295 行）、悬挂归一、6 个重叠刹车阈值（含会误伤多步查询的 `max_tool_errors`）、`check_answerable`、血缘过期拦截；`orchestrator.py` 硬编码 `spans_json=[]` |
| `api/` | 约 9.2k 行（`store.py` 约 4.5k 行） | 会话鉴权、`UserContext` 解析、SSE、会话落库；`create_user_with_access` 已单事务 | 部门治理约 930 行（store）+ 754 行（`routes_departments.py`，**含 2 个实证越权漏洞**）、`/setup`、注册审批、报告/快照/溯源、偏好、重复的 `/admin/assets/*`；`draft-commit` 提交变更表时未联动标记受影响认证指标为 `incompatible`；`app.py` 未装配 `setup_telemetry()` |
| `db/` | 迁移已演进至 `0004_llm_model_profiles` | 认证/权限/语义/数据源/模型配置池/审计表 | `checkpointer.py`、部门 4 张表、`roles.dept_id`、`skills`/`user_preferences`/`semantic_events`、`chat_sessions.pending_interrupt_json` |
| `semantic/` `memory/` `data/` `observability/` | 约 11.8k 行 | 护栏、适配器、执行器、Parquet、检索、指纹漂移（`upsert_draft_result` / `draft-preview`）、审计与 `PostgresSpanExporter` | `check_answerable`、`SkillRegistry`、偏好、血缘 DAG、零调用 `validate_cached_sql`（死代码）、空结果探针、零调用的孤立方法 `detect_schema_drift()`（死代码）、未接线的 `PostgresSpanExporter` |
| `web/src` | 已完成 `governance-ux-and-model-registry` | 代理、`page.tsx`、`ChatPane`、`ReportCanvas`、`ChartCard`、`echarts-builder`；模块化 `AdminConsole.tsx`（178 行）+ `DatasourcesPanel` + `DraftReviewModal` + `ModelsPanel`（模型配置池）+ `SemanticCatalogPanel`（含 `pickers/` 级联下拉与全类型一键认证）+ `UsersRolesPanel` + `AuditPanel` | `DepartmentsPanel.tsx`、`DepartmentSwitcherModal.tsx`、`setup/`、`register/`、`pending/`；HITL/偏好/溯源/导出/快照 UI；12 种图表；`AuditPanel` 尚未展示 `spans_json` 步骤耗时 |
| `tests/` | 约 23.4k 行 + 新增 `test_governance_ux_backend.py` & `governance-ux.test.tsx` | 护栏红队、契约、适配器、编排器主路径、治理 UX 与模型池测试 | Judge、偏好、血缘、Checkpointer、部门、HITL 相关测试 |

**已完成的关联 Change**
- `platform-governance-console`（20/20 任务已完成）
- `tianji-evals-and-semantic-pack`（14/14 任务已完成）
- `governance-ux-and-model-registry`（17/17 任务已完成，工作区未提交：`0004_llm_model_profiles`、`AdminConsole.tsx` 178 行壳子、`DraftReviewModal.tsx`、`pickers/`、语义全类型一键认证按钮）

**约束**
- `AGENTS.md` 红线保持不变：只读 AST 护栏全套（含三态可加性与防扇出）、数据源密码加密、`agent/` 不直接依赖 DB/FastAPI、编排只用 `langgraph`、`ChartSpec` 是纯数据、中间结果落不可变 Parquet、DuckDB 现拉现毁。
- 「人类逐行审查」：单个 PR 尽量控制在 400 行**新增/修改**以内；纯删除的 PR 可以更大，但必须单独成批，方便审查。
- 保护本地 PG 现有数据：本地已跑通 `0004_llm_model_profiles` 并配好数据源、模型密文与语义资产，因此不再推倒合并迁移清库，改为追加 `0005` 增量清理迁移。
- 保护已完成治理体验：保留 `governance-ux-and-model-registry` 的全部面板、弹窗、选择器与认证按钮。

## Goals / Non-Goals

**Goals:**
- 主链路（见 `core-qa-flow` spec）在每个阶段结束时都能跑通，并有离线测试守住。
- 删掉确认无用或暂不在主链路的模块与对应测试，同时**彻底消除现存部门两级治理中的 2 个高危越权漏洞**。
- 修补 2 个真正影响日常排查与准确率的缺口：**接上线 OTel 导出器填充 `audit_traces.spans_json` + `AuditPanel` 展开耗时**、**补齐 `draft-commit` 漂移表对依赖认证指标的 `incompatible` 联动标记**。
- 在 4 个位置保留扩展点：工具注册表（`AgentToolExecutor.register`）、可选 `checkpointer` 参数、`WarehouseAdapter` 协议、`ChartType` 枚举 + 循环末尾的结论后置校验钩子。
- 完整保留 `governance-ux-and-model-registry` 的管理台体验和本地 PG 已有配置数据。

**Non-Goals:**
- 不改护栏的安全语义，不改 Doris/MySQL 适配器，不改 LLM 路由内部实现。
- 不新增任何业务功能（包括 SSO、导出、报告分享）。
- 不重写 `SemanticCatalogPanel.tsx`、`ModelsPanel.tsx`、`DraftReviewModal.tsx` 或 `pickers/`。
- 不改 CI/CD workflow（`pr-risk-triage.yml` 里的 `sandbox` 路径规则可以留着，不影响结果）。

## Decisions

### D1 保留 LangGraph，但只用最小的 2 节点图，不接 Checkpointer
- **选择**：`model ⇄ tools` 两个节点，`compile()` 时不传 checkpointer；`AgentOrchestrator(checkpointer: BaseCheckpointSaver | None = None)` 保留这个参数作为扩展点。多轮对话由 API 层从 `chat_turns` 读出最近 N 轮，放进 `AgentTurnRequest.history`。`routes_chat.py` 不再调用 `graph.aget_state`，改为直接使用 `run_stream` 最后一条事件携带的 `AgentTurnResult`。
- **替代方案**：①改成纯 `async` 循环，彻底不用 LangGraph：代码更少，但违反 `AGENTS.md`「编排仅用 langgraph」，以后加 HITL 还得迁回来。②继续保留 PG Checkpointer：主链路里没有中断，它只剩「崩溃续跑」一个用途，却要多维护 314 行代码、795 行测试和一个依赖。
- **结果**：可删 `db/checkpointer.py`、`agent/reconcile.py`、`langgraph-checkpoint-postgres` 依赖和 `pending_interrupt_json` 字段。

### D2 工具从 7 个收敛到 4 个（保留 DuckDB）
- 保留 `retrieve_context`、`run_warehouse_sql`、`run_duckdb_sql`、`render_report_block`；删除 `load_skill`、`ask_user`、`propose_memory`。
- **为什么保留 DuckDB**：测试数仓分为 Doris + MySQL 两套，跨源 Join 是真实存在的问题类型（`tianji` 的 `02_asset_doris_mysql` 主题），而且相关代码只有约 300 行，测试很完备。删掉以后要做跨源问数还得重写。
- **为什么删 `ask_user`**：需要澄清时，模型直接在结论里反问即可，用户下一轮回答就行，不需要中断 / 恢复这套机制。

### D3 单一运行策略，合并收敛为三道刹车（约 50 行）
- `core/policy.py` 只保留一套标准策略：`max_steps=15`、`max_sql_retries=3`（连续可恢复 SQL 错误上限，执行成功即清零）、`max_consecutive_repeats=2`（连续完全相同的规范化工具调用上限）、`number_grounding=True`。`brakes.py` 精简并入循环（约 50 行）。
- **为什么删除 `max_tool_errors`**：旧实现跨整轮累计不复位。如果模型查 Doris 表 A 试错 2 次后成功，再查 MySQL 表 B 试错 1 次（其实下一轮就能改对），整轮累计错 3 次就会被提前误杀，伤害正常多步分析。
- **为什么保留 `max_consecutive_repeats=2`**：如果模型发呆变成复读机，连续拿一模一样的参数反复调用不报错的工具（如 `retrieve_context("昨日消耗")`），SQL 重试刹车不会触发；只靠 `max_steps=15` 会白白烧掉 15 轮 Token，而保留这道刹车（约 10 行）可在第 3 次重复时立刻止损。
- **移除**：`max_tool_errors`、`max_identical_calls`、`max_consecutive_invalid_args`。

### D4 结论质量只保留 0-Token 数字溯源
- `judge.py` 只保留 `verify_answer_numbers` 调用 + 1 次重写 + 确定性兜底摘要（约 80 行），并入循环末尾的结论后置校验钩子；删除 Self-Judge、风险横幅和 `judge_status`。
- **理由**：零 Token、确定性，是防止编造数字的最低成本手段；Self-Judge 每轮要多 1～2 次模型调用，而且只在已经删掉的 Deep 模式下生效。

### D5 删除 `check_answerable`，拒答改由检索结果驱动
- 检索后没有任何授权表时，`retrieve_context` 返回空资产加明确提示，Prompt 规则要求模型这时直接说明「没有可用的数据」，不生成 SQL。越权与禁查列仍由护栏以 Fail-Closed 方式兜底。
- **代价**：模型可能尝试猜表名，但护栏的表白名单会以可恢复错误拦下，最多消耗 3 次重试。

### D6 权限模型：彻底删除部门两级治理，回归「用户 → 角色 → 表授权 + 用户 RLS」
- 删除 `departments`、`department_members`、`department_invitations`、`department_table_grants`、`roles.dept_id`、`routes_departments.py`、`DepartmentsPanel.tsx`、`DepartmentSwitcherModal.tsx` 和部门表上限的交集逻辑；`resolve_user_context` 恢复为角色并集 + 用户 RLS + Fail-Closed。
- 管理员是 `users.is_admin`；账号只能由管理员创建，首个管理员沿用 `.env` 的 `bootstrap_initial_admin`（建用户与绑权限的 `create_user_with_access` 已是单事务）。
- **已实证的 2 个现存越权漏洞（删除的直接依据）**：
  1. **漏洞 A（自造免死金牌角色绕过 RLS）**：`enforce_department_table_ceiling`（`src/datapilot/api/rbac.py`）只校验表名与列名，未禁止部门角色设置 `allow_all_rows=True`；且 `update_department_member_permissions`（`src/datapilot/api/routes_departments.py`）未禁止部门管理员给自己绑定部门角色。部门管理员可创建勾选 `allow_all_rows=True` 的部门角色并赋给自己或成员，在 `resolve_user_context` 中直接放行全行数据，架空平台超管设置的 RLS。
  2. **漏洞 B（表级作用域顶掉平台全局 RLS）**：`replace_user_rls_scopes_for_tables`（`src/datapilot/api/store.py`）会删除并重写用户在该表上的 `user_rls_scopes`，而 `resolve_user_context`（`src/datapilot/api/rbac.py`）允许单表规则直接覆盖全局 `*` 规则。部门管理员只要对部门上限内的表写入更宽的条件（如 `country_code IN ('US','CN','JP')`），即可覆盖平台超管配的全局 `*: country_code = 'US'`。
- **替代方案**：保留部门并逐一修补上述漏洞。仍需长期维护 4 张表、双层管理员模型和约 1.6k 行高风险鉴权代码，而当前并无真实多部门委托管理需求。

### D7 DataObject：只登记，不做失效
- `memory/lineage.py` 只保留 `record_object` 和 `get_object(session_id, obj_id)`（约 80 行），去掉失效 DAG 和局部重算；`memory/preferences.py` 整个删除。`memory/` 目录保留，以免变动 `AGENTS.md` 中的模块划分。

### D8 删除技能库，业务说明统一走语义层的 `business_rules`
- 删除 `semantic/skills.py`、`skills/` 目录和 `skills` 表；Prompt 中的技能目录段一并删除。图表模板 JSON 前端从未读取过；分析 SOP 只在 Deep 模式下用到。
- 这与 ADR-04「业务规则零硬编码、在语义层维护」一致；以后要恢复技能，可以作为新工具通过工具注册表挂回。

### D9 图表从 12 种收敛到 7 种
- 保留 `line`、`bar`、`stacked_bar`、`pie`、`dual_axis`（投放场景常用的「花费 vs ROAS」）、`kpi_card`、`table`；删除 `stacked_area`、`funnel`、`waterfall`、`heatmap`、`scatter`。
- 需要同步改 `core/contracts.py`（枚举 + 资格矩阵）、`agent/prompt.py`、`web/src/lib/types.ts`、`echarts-builder.ts`、`ChartCard.tsx` 和对应测试。

### D10 管理台：保留已升级的 5 个模块化面板（只删部门，不回退极简版）
- 保留现有的模块化 `AdminConsole.tsx`（178 行壳子）及 5 个已升级面板：
  1. `DatasourcesPanel.tsx`（加密配置、热重载、触发扫描预览 `DraftReviewModal.tsx`）
  2. `ModelsPanel.tsx`（`0004_llm_model_profiles` 双层加密模型配置池 + 5 角色下拉绑定 + 防自动填充）
  3. `SemanticCatalogPanel.tsx`（`pickers/` 级联可搜索表列选择器、`FieldHint` 中文说明、全类型一键认证/规则启停、YAML 导入导出、向量重建）
  4. `UsersRolesPanel.tsx`（移除部门相关控件，保留 Master-Detail 角色编辑、建用户/停用/重置密码与用户 RLS）
  5. `AuditPanel.tsx`（SQL 护栏审计 + 新增 Trace 行展开查看 `spans_json` 步骤耗时明细）
- 删除：`DepartmentsPanel.tsx`、`DepartmentSwitcherModal.tsx` 和后端重复的 `/admin/assets/*` 端点；把 `RoleTableGrantInput` 等共享模型从 `routes_departments.py` 移回 `routes_admin.py`；修复 `routes_semantic.py` 每次单条 upsert 都调用 `export_bundle()` 的问题（改为只返回单条记录）。

### D11 数据库迁移：保留 `0001`–`0004`，追加 `0005_simplify_core_qa_flow.py` 增量清理
- **选择**：不推倒合并 `0001`–`0003`，也不清空重建本地 PostgreSQL。在 `0004_llm_model_profiles` 之上新增 **`0005_simplify_core_qa_flow.py`**，精确删除已废弃的表（`departments`、`department_members`、`department_invitations`、`department_table_grants`、`user_preferences`、`skills`、`semantic_events`）和废弃列（`roles.dept_id`、`chat_sessions.pending_interrupt_json`，以及随快照/溯源/偏好移除的 `chat_turns` 对应冗余列）。
- **理由**：本地开发库已完成 `0004` 迁移并存有已加密的数据源、模型配置池和语义资产，增量清理迁移可无损保留现有数据，并支持回滚演练。
- **替代方案**：推倒合并成新的 `0001_initial_schema.py` 并 `docker compose down -v`。会破坏现有本地数据并强迫重新配置与导入 YAML，当前收益远低于成本。

### D12 `store.py`：先删再拆，内存双实现最后单独处理
- 前几个阶段只做删除（部门、报告、快照、偏好、重复的管理查询），`store.py` 预计降到约 2k 行。
- 最后一个阶段再按职责拆成 `auth_store.py`、`rbac_store.py`、`chat_store.py`，并去掉 58 处内存分支；API 单测改用按路由需要编写的小型 Fake，PG 行为由 L2 集成测试覆盖。这一步改动大、风险中等，继续保持可选。

### D13 接上线 OTel 导出器并补齐 Trace 步骤耗时可视化
- **背景**：当前 `audit_traces` 和 `sql_audit_logs` 总账已正常落库，但 `orchestrator.py` 硬编码了 `spans_json=[]`，且 `app.py` 从未调用 `setup_telemetry()` 装配 `PostgresSpanExporter`，导致排查「系统卡顿、接口慢」时看不到检索、LLM 调用、护栏和数仓查询各自的耗时拆分。
- **方案**：
  1. 在 `src/datapilot/api/app.py` lifespan 中调用 `setup_telemetry()`（挂载 `PostgresSpanExporter`），将 `runtime.tracer` 和 `span_exporter` 注入 `AgentOrchestrator`（支持关闭时优雅 `shutdown()`）。
  2. 在 `agent/orchestrator.py` 与关键执行边界（语义检索、LLM 推理调用、SQL 护栏/数仓执行）使用 `trace_span` 记录耗时与状态。
  3. 在 `AgentOrchestrator._persist_audit_trace()` 中调用 `exporter.drain_spans(trace_id=result.trace_id)` 将本轮 Spans 序列写入 `audit_traces.spans_json`（替代硬编码 `[]`）；仅清理真正无调用的死辅助函数（如 `observability/logging.py` 中未使用的函数，以及若被 `drain_spans` 替代的冗余入口）。
  4. `GET /api/v1/admin/audit/traces` 原样返回 `spans_json`，`web/src/components/admin/AuditPanel.tsx` 在 Trace 列表支持点击展开某条记录，按时间顺序展示各步骤名称、耗时（ms）、状态及关键错误码。
- **收益**：改动约 40–80 行，复用已有 `observability/tracing.py` 设施，直接定位免费模型排队、Embedding 或数仓慢查瓶颈。

### D14 结构漂移检测收口：删孤立死函数，修补 `draft-commit` 指标联动
- **背景**：代码实查发现两套实现——孤立方法 `SemanticStore.detect_schema_drift()`（`semantic/store.py`）确实零调用，但指纹比对（`schema_fingerprint`）已经在 `upsert_draft_result` 和 `draft-preview` 中运行；唯独 `draft-commit`（`routes_semantic.py`）在提交已变更表时未联动标记依赖该表的已认证指标，导致数仓改名/删列后旧指标仍保持 `certified`，AI 继续用旧字段写 SQL。
- **方案**：
  1. 删除零调用的孤立方法 `SemanticStore.detect_schema_drift()`。
  2. **保留** `compute_schema_fingerprint` 与 `draft-preview` 的 `new / drifted / unchanged` 分类及 `added_columns / removed_columns` 展示。
  3. **修补 `draft-commit`**：在 `commit_datasource_draft` 中检测到某表 `old_fp != new_fp` 且原状态为 `certified`（或已有引用指标）时，复用 `SemanticStore._mark_affected_metrics_incompatible()`（事务内执行）将引用该表的已认证指标标为 `incompatible`，并在 `DraftCommitResponse` 返回 `affected_metrics` 清单（ID 与名称）。
  4. `DraftReviewModal.tsx` 在提交成功结果页展示受影响指标提醒（若有），引导管理员前往语义资产面板核对公式并一键重新认证。

## Risks / Trade-offs

- [删除过程中主链路被悄悄破坏] → 第 1 阶段先建立离线主链路测试（脚本化 Fake LLM + Fake 适配器 + Fake 检索，同时断言非空 `spans_json`），之后每个 PR 都必须通过；每个阶段结束后再跑一次实库集成测试。
- [`routes_chat.py` 通过 `graph.aget_state` 隐式读取状态，改造后可能静默丢失 `sql_logs`/`charts`] → 改成显式使用 `AgentTurnResult`，并在主链路测试里断言 `chat_turns` 各字段都不为空。
- [前端仍在处理已删除的事件类型] → 后端事件枚举和前端 `types.ts` 在同一阶段同步删除；`api-sse.test.ts` 覆盖剩下的事件类型。
- [删除 `check_answerable` 后模型可能乱猜表名] → 护栏表白名单兜底，最多重试 3 次；在 L3 评测中观察拒答准确率。
- [OTel `PostgresSpanExporter` 缓冲若未按 `trace_id` 清理可能内存累积] → 在 `_persist_audit_trace` 的 `try/finally` 路径确保 `drain_spans(trace_id=...)` 总是清空当前轮次 span，并在异常退出路径同样持久化或丢弃。
- [`draft-commit` 自动标指标 `incompatible` 可能让刚修改注释或无关列类型的表触发复核] → 仅在 `schema_fingerprint` 真实变化（列名或数据类型改变）时触发，纯改中文描述/别名不触发；管理员在列表点一次「重新认证」即可恢复。
- [Self-Judge 删除后，没有数字的推理错误不再被拦截] → 接受这个取舍；循环末尾保留后置校验钩子，有真实需求时再挂回来。
- [文档与 `AGENTS.md` 跟代码不一致] → 最后一个阶段统一更新 `docs/06/07/08` 和 ADR；`AGENTS.md` 的改动先给用户确认。

## Migration Plan

按阶段分别提交 PR，每个阶段结束时都必须通过全部离线门禁和主链路测试：

1. **安全网**：新增离线主链路测试（含三道刹车、非空 `spans_json` 断言），记录当前门禁基线。
2. **治理收缩（含消除 2 个越权漏洞）**：删除部门 / `/setup` / 注册审批（后端路由、store、RBAC 交集、前端页面与 `DepartmentsPanel.tsx`），保留 `create_user_with_access` 单事务原子性测试。
3. **Agent 内核收缩**：2 节点图、4 个工具、单一策略、**三道刹车**、数字溯源钩子；删除 Checkpointer 和恢复端点；`routes_chat` 改为读取 `AgentTurnResult` 并加载历史。
4. **前端对话契约清理**：删除 HITL、偏好、风险横幅、模式选择、溯源、导出和快照相关 UI。
5. **外围模块清理与两项定点修复**：
   - 删除偏好记忆、技能库、血缘失效、SQL 缓存门禁、空结果探针、孤立方法 `detect_schema_drift()`、业务事件、报告/快照/偏好端点、`sandbox/`、`evolution/`。
   - **修复 `draft-commit`**：结构变更表联动将引用它的已认证指标标为 `incompatible` 并返回受影响列表。
   - **接上线 OTel**：`app.py` 装配 `setup_telemetry()`，打点检索 / LLM / SQL 步骤，`drain_spans` 写入 `audit_traces.spans_json`。
6. **图表收敛到 7 种。**
7. **管理台收口（保留升级体验）**：保留 `AdminConsole.tsx`（178 行）及 5 个已升级面板，移除部门控件与 `/admin/assets/*`，修复 `routes_semantic.py` 单条 upsert 返回值，并在 `AuditPanel.tsx` 新增 Trace 步骤耗时展开视图。
8. **增量数据库迁移 `0005_simplify_core_qa_flow.py`；`store.py` 拆分（可选）。**
9. **文档、依赖、全量门禁、独立 OCR 审查、实库端到端走查**；更新 `tianji-evals-and-semantic-pack` 走查步骤说明。

**回滚**：每个阶段都是独立提交，出问题直接 `git revert` 对应 PR；`0005` 提供 `downgrade()`（或通过 PG 备份恢复），本地数据默认不受影响。

## Open Questions

1. ~~**`platform-governance-console` 怎么处理？**~~ **已解决**：`platform-governance-console`、`tianji-evals-and-semantic-pack` 和 `governance-ux-and-model-registry` 均已实现完毕；本 change 保留其数据源、模型配置池（`0004`）、语义预览审阅与下拉选择器体验，仅删除部门/注册/审批部分。
2. ~~**是否合并迁移（D11）？**~~ **已解决**：保留 `0001`–`0004`，改为追加增量清理迁移 `0005_simplify_core_qa_flow.py`，不清空本地 PG。
3. ~~**OTel 导出器与结构漂移检测怎么处理？**~~ **已解决**：OTel 接上线填充 `spans_json` 并在 `AuditPanel` 展开；漂移检测删孤立 `detect_schema_drift()`，保留指纹预览并修补 `draft-commit` 联动标记受影响认证指标。
4. ~~**刹车保留几道？**~~ **已解决**：合并收敛为 3 道（`max_steps=15`、`max_sql_retries=3`、`max_consecutive_repeats=2`）。
5. **`store.py` 是否拆分并去掉内存双实现（D12 第二步）？** 推荐做，但放在最后单独一个 PR；如果想先求稳，也可以只删不拆。
6. **图表保留哪几种（D9）？** 推荐 7 种；如果近期就要做订阅漏斗，就把 `funnel` 一起保留。
7. **`AGENTS.md` 是否同步修改？** 需要改的是 4.1 节的 `skills/`、`sandbox/` 和 4.2 节中 `agent/`（PG 断点续传、悬挂归一、`Self-Judge`/`Explore`/`Parallel Worker` 子体）以及 `memory/`（偏好）的描述。推荐改，因为不改的话，之后 Agent 会照着旧规范把这些能力加回来。
