## Why

DataPilot 还没在真实业务场景规模化用起来，代码却已经把很多「以后可能要」的能力（快/慢双模、大纲人工确认、独立大模型裁判、断点续传、偏好记忆、血缘失效重算、部门两级治理、自助注册审批、技能热更新、报告快照……）都做了。先前审计结果：后端约 3.2 万行、测试约 2.3 万行，真正支撑「问一句 → 出 SQL → 安全执行 → 出图和结论」这条主链路的只有其中三到四成。这些额外能力让每次改动都要牵动一大片代码和测试，人工逐行审查的负担也很重，还带进了 **2 个实证可复现的高危权限漏洞**（现存部门两级治理模块中，① `enforce_department_table_ceiling` 未禁止部门角色开启 `allow_all_rows=True`，且 `update_department_member_permissions` 未禁止部门管理员给自己绑定部门角色，部门管理员可自建全行放行角色绕过平台 RLS；② `replace_user_rls_scopes_for_tables` 直接覆盖单表 `user_rls_scopes`，叠加 `resolve_user_context` 中表级作用域覆盖全局 `*` 作用域，部门管理员可放宽下属的平台全局行权限）。

本提案最早起草于 `2026-12-19`；此后 `platform-governance-console`、`tianji-evals-and-semantic-pack` 和 `governance-ux-and-model-registry` 已陆续落地（包括 `0004_llm_model_profiles` 双层加密模型配置池、`AdminConsole.tsx` 模块化拆分至 178 行、`DraftReviewModal` 扫描预览审阅弹窗、`web/src/components/admin/pickers/` 级联表列下拉选择器，以及语义资产全类型一键认证）。本次修订对齐到最新代码基线：删冗余但不误删已完成的治理体验，并通过增量迁移 `0005` 保留本地数据库中的现有配置与语义资产。

所以本次聚焦第一原则：**只保留跑通主链路必需的能力与已落地的易用治理体验，修补两个真正影响日常排查与准确率的缺口（OTel 步骤耗时接线、`draft-commit` 漂移指标联动），并在几个关键位置留好扩展点**。

## What Changes

**保留并作为验收标准的主链路**：自然语言提问 → 检索语义资产 → 拼接上下文 → 大模型生成 SQL → AST 安全护栏（只读 / 子查询 RLS / 禁查列 / 分区裁剪 / 三态可加性与防扇出）→ Doris/MySQL 只读执行 → Parquet 落盘 → 大模型分析结果并输出 `ChartSpec` → SSE 推给前端 → 前端渲染图表和结论（同时把步骤级耗时写入 `audit_traces.spans_json`）。护栏或执行报错时，大模型可以改写 SQL 再试（多步 ReAct）。

**删除（BREAKING）**：
- **BREAKING** Agent 层：删除 `Auto/Fast/Deep` 三种模式和自动路由、Deep 大纲人工确认（HITL）、`ask_user` 中断反问、`propose_memory` 偏好提案与防篡改扫描、`load_skill`、独立 `Self-Judge` 裁判与风险横幅、三级上下文压缩、悬挂 `tool_calls` 归一、开场答不答得了的预检（`check_answerable`），以及 6 个刹车阈值中会误伤正常多步查询或重复计数的部分（`max_tool_errors`、`max_identical_calls`、`max_consecutive_invalid_args`）。改成单一运行策略，收敛为 **三道刹车**：`max_steps=15`、`max_sql_retries=3`（成功即清零）、`max_consecutive_repeats=2`（连续一模一样调用防复读机空烧 Token）。
- **BREAKING** 断点续传：删除 LangGraph PostgreSQL Checkpointer（`db/checkpointer.py`、`langgraph-checkpoint-postgres` 依赖）和 `POST /api/v1/chat/resume/stream`；多轮对话的上下文改为从 `chat_turns` 历史中读取。
- **BREAKING** 账号与治理：彻底删除部门 / 部门成员 / 邀请码 / 部门表上限 / 部门管理员这套两级治理（消除上述 2 个实证越权漏洞）、零用户 `/setup` 向导、自助注册与待审批流程（`/register`、`/pending`）。账号改为由管理员创建，首个管理员沿用 `.env` 启动时初始化；权限回归简洁的「用户 → 角色 → 表/列授权 + 用户 RLS」。
- 记忆与技能：删除显式确认的偏好记忆（`memory/preferences.py`、`user_preferences` 表和接口）、血缘失效 DAG（只保留 DataObject 的登记和查找）、`SkillRegistry`、`skills/` 出厂技能库和 `skills` 表。
- 工作台附加功能：删除「我的报告」列表、冻结报告快照与历史快照横幅、点数字定位原始数据（前端溯源）、PNG/CSV/MD 导出、偏好设置弹窗。
- 数据层死代码与附加门禁：删除零调用的 SQL 缓存门禁（`validate_cached_sql` / `SqlCacheEntry`）、空结果三级探针、零调用的孤立方法 `SemanticStore.detect_schema_drift()`、`semantic_events` 业务事件，以及空的 `sandbox/` 和 `evolution/` 目录及相关死引用。
- 图表：从 12 种收敛到 7 种（`line`、`bar`、`stacked_bar`、`pie`、`dual_axis`、`kpi_card`、`table`），`ChartType` 枚举保留为扩展点。

**保留、修复并对齐最新基线**：
- **管理台保留已落地的 5 个模块化面板**（现有 `AdminConsole.tsx` 已拆分至 178 行壳子，直接保留不重写）：数据源（密码加密 + 热重载 + `DraftReviewModal` 扫描预览审阅弹窗）、模型配置池（`0004_llm_model_profiles` 双层加密配置池 + 5 角色下拉绑定 + 热重载）、语义资产（`SemanticCatalogPanel.tsx` + `pickers/` 级联可搜索表列选择器 + `FieldHint` 中文说明 + 全类型一键认证/规则启停 + YAML 导入导出 + 触发起草 + 重建向量）、用户与权限（`UsersRolesPanel.tsx` 去掉部门控件，保留建用户 / 停用 / 重置密码 + 角色表授权 + 用户 RLS）、SQL 与 Trace 审计（`AuditPanel.tsx` 新增 Trace 步骤耗时展开视图）。仅删除 `DepartmentsPanel.tsx` 和重复的 `/admin/assets/*`。
- **修复结构漂移检测收口**：删除零调用的孤立方法 `SemanticStore.detect_schema_drift()`，但**保留** `schema_fingerprint` 指纹与 `draft-preview` 新增/删除列高亮对比，并**修补 `draft-commit`**：提交结构有变的表时，自动将引用该表的已认证指标标为 `incompatible`，同时返回受影响指标清单供 `DraftReviewModal` 提示核对并一键重新认证。
- **接上线 OTel 导出器**：保留并在 `app.py` 装配 `setup_telemetry()` + `PostgresSpanExporter`，在检索 / LLM / SQL 关键步骤打 `trace_span`，于 `AgentOrchestrator._persist_audit_trace` 中按 `trace_id` 将真实步骤耗时写入 `audit_traces.spans_json`（替代硬编码 `[]`），并在 `AuditPanel.tsx` 支持点开查看各步骤耗时，直接支撑卡顿定位。
- **保留核心能力**：`run_duckdb_sql` 跨源二次计算（Doris + MySQL 的 Join 是真实需求）、0-Token 数字溯源核查（零成本防止编造数字）、混合检索（向量 + `pg_trgm` + 值锚点 + 没有 Embed 时的目录兜底）、`SemanticDrafter`（冷启动生成语义资产的唯一自动化手段）、4 角色 LLM 路由的配置结构。
- **增量数据库迁移**：保留 `0001`–`0004` 迁移历史不推倒重建，追加 `0005_simplify_core_qa_flow.py` 增量清理迁移（删除废弃表/列），不清空本地 PostgreSQL 数据与现有配置。

## Capabilities

### New Capabilities
- `core-qa-flow`：把端到端主链路定为验收契约（含三道刹车与非空 `audit_traces.spans_json`）。离线（Fake LLM + Fake 数仓）和实库两种方式都必须能从提问一路跑到图表加结论。
- `admin-runtime-configuration`：管理员在线配置数据源、双层模型配置池（`llm_model_profiles`）、语义资产（含扫描预览审阅、全类型认证与漂移联动）、以及 Trace 步骤级耗时审计。

### Modified Capabilities
- `agent-atomic-tools-and-lineage`：7 个工具收敛为 4 个；删除开场预检、血缘过期拦截和偏好提案；图表资格校验不再依赖 Skill。
- `agent-harness-and-error-contracts`：快/慢双档改为单一策略，6 个刹车阈值收敛为 3 道（`max_steps=15`、`max_sql_retries=3`、`max_consecutive_repeats=2`）。
- `agent-langgraph-kernel-and-checkpointer`：删除 PG Checkpointer、悬挂归一、模式路由、大纲 HITL 和独立刹车节点；事件流里不再有中断事件；接入 OTel 导出器并写入非空 `audit_traces.spans_json`。
- `agent-prompt-and-context-compaction`：三段式 Prompt 简化为「固定前缀 + 语义资产 + 历史」；三级压缩改为按 Token 预算截断历史。
- `agent-quality-gates-and-self-judge`：去掉 `Self-Judge`，数字溯源核查在唯一策略下强制执行。
- `auth-and-rbac`：删除部门两级治理（含 2 个实证越权漏洞）、自助注册和审批，改为管理员创建账号；管理接口只保留用户、角色和 RLS 管理。
- `memory-lineage-and-preferences`：血缘 DAG 改为会话级 DataObject 登记表；删除偏好记忆。
- `parquet-duckdb-and-post-gates`：删除空结果探针，统一执行入口同步调整。
- `semantic-catalog-retrieval-and-skills`：删除开场预检、技能库、孤立方法 `detect_schema_drift()` 和业务事件扩展；保留指纹漂移检测与 `draft-preview` 对比，并修补 `draft-commit` 联动标记受影响认证指标为 `incompatible`。
- `sql-ast-guardrails`：删除零调用的 SQL 缓存门禁。
- `data-lineage-and-chart-contracts`：图表资格校验按 7 种图表计算。
- `workbench-api-and-streaming`：删除恢复执行接口、报告和快照持久化、偏好接口；数据对象只从 Parquet 读取。
- `web-analysis-workbench`：工作台去掉模式选择、HITL 卡片、风险横幅、报告标签页、溯源和导出；图表收敛到 7 种；保留已升级的 5 面板管理台（仅删部门面板与控件），并新增 `AuditPanel` Trace 步骤耗时展开视图。

## Impact

- **后端**：`agent/`（收敛为 2 节点图、4 工具、3 道刹车、接入 `trace_span` 与 `drain_spans`）、`api/`（删除 `routes_departments.py` 与 `/admin/assets/*`，修补 `routes_semantic.py` 的 `draft-commit` 联动指标标 `incompatible`，`app.py` 装配 `setup_telemetry()`，`store.py` 删除部门/报告/快照/偏好相关部分）、`db/`（删除 `checkpointer.py`；保留 `0001`–`0004`，新增增量清理迁移 `0005_simplify_core_qa_flow.py`）、`memory/`、`semantic/`（仅删孤立 `detect_schema_drift()`、技能库、`check_answerable`、`semantic_events`）、`data/`（删 `validate_cached_sql` 与空结果探针）、`observability/`（启用并接线 `PostgresSpanExporter`）、`core/policy.py`。
- **前端**：`ChatPane.tsx`、`page.tsx`、`ReportCanvas.tsx`、`WorkbenchSidebar.tsx`、`echarts-builder.ts`、`api.ts`、`types.ts` 瘦身；保留 `AdminConsole.tsx`（178 行）、`DatasourcesPanel.tsx`、`DraftReviewModal.tsx`、`ModelsPanel.tsx`、`SemanticCatalogPanel.tsx`、`pickers/`、`UsersRolesPanel.tsx`（移除部门控件）与 `AuditPanel.tsx`（新增 Trace 步骤耗时展开）；删除 `setup/`、`register/`、`pending/`、`DepartmentSwitcherModal.tsx`、`DepartmentsPanel.tsx`、`provenance.ts`、`export.ts`。
- **API（BREAKING）**：删除 `/chat/resume/stream`、`/auth/setup*`、`/auth/register`、`/departments/*`、报告 / 快照 / 偏好相关端点、`/admin/*/approve|reject`、`/admin/assets/*`；增强 `POST /api/v1/admin/semantic/datasources/{id}/draft-commit`（返回受影响指标清单）与 `GET /api/v1/admin/audit/traces`（返回非空 `spans_json`）。
- **依赖**：移除 `langgraph-checkpoint-postgres`；通过 `0005_simplify_core_qa_flow.py` 删除 `skills` / `user_preferences` / `semantic_events` / 部门 4 张表以及 `roles.dept_id` / `chat_sessions.pending_interrupt_json` 等废弃列（保留 `0004` 的 `llm_model_profiles` 和所有现有数据）。
- **测试**：删除或重写 Judge、偏好、血缘失效、Checkpointer、部门、HITL 相关测试；新增三道刹车（连续重复熔断 + 多步查询不被累计错误误杀）、`draft-commit` 漂移联动标 `incompatible`、非空 `spans_json` 与 `AuditPanel` 展开耗时测试；护栏红队测试、架构边界测试、契约测试和适配器测试保持不动。
- **相关 Change 状态对齐**：`platform-governance-console`、`tianji-evals-and-semantic-pack` 和 `governance-ux-and-model-registry` 均已完成（任务全部勾选）；本 change 落地后，需同步把 `tianji-evals-and-semantic-pack` 中的端到端走查说明对齐到「`.env` 管理员 → 配置数据源和模型配置池 → 预览导入语义资产 → 建用户和角色 → 问数」。
- **文档**：同步更新 `docs/06`、`docs/07`（ADR-01/03/06/07/08）、`docs/08`，以及 `AGENTS.md` 中关于 `memory/`、`skills/`、`sandbox/` 和 Checkpointer 的描述（需用户确认）。
