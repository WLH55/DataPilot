## 1. 安全网：守住主链路

- [x] 1.1 新增 `tests/unit/test_core_qa_flow.py`：用脚本化 Fake LLM（`retrieve_context` → `run_warehouse_sql` → `render_report_block` → 结论）、内存 Fake `WarehouseAdapter`、Fake 语义检索和 Fake store，通过 `POST /api/v1/chat/stream` 跑通一轮，断言 `sql_executed` / `chart_block` / `final_report` / `turn_saved` 事件都出现，写入的 `chat_turns` 字段完整，且 `audit_traces.spans_json` 非空；再加「护栏可恢复错误 → 改写后成功」、「连续重复调用触达上限终止」和「禁查列直接拒答」三个用例。
- [x] 1.2 在改动前运行全部离线门禁（`uv sync --locked`、`ruff check`、`ruff format --check`、`mypy`、`pytest -m "not eval and not integration" --cov`）和前端门禁（`pnpm --dir web typecheck/lint/test/build`），记录基线（耗时、覆盖率、失败项）到 PR 描述里。

## 2. 治理收缩：删除部门（含消除 2 个越权漏洞）、`/setup` 与注册审批

- [x] 2.1 把 `RoleTableGrantInput` 等共享模型从 `api/routes_departments.py` 移到 `api/routes_admin.py`，然后删除 `routes_departments.py` 及其在 `app.py` 中的注册。
- [x] 2.2 删除 `store.py` 中的部门、邀请码、成员、部门表上限、`replace_user_rls_scopes_for_tables`、`register_user_with_optional_invite`、`setup_first_admin` 和审批 / 拒绝逻辑；在 `rbac.py` 的 `resolve_user_context` 里去掉部门上限交集，删除 `enforce_department_table_ceiling` 与 `DepartmentTableGrantRecord`，保持「角色并集 + 用户 RLS + Fail-Closed」。
- [x] 2.3 删除 `routes_auth.py` 中的 `/setup-status`、`/setup`、`/register`，以及 `routes_admin.py` 中的审批端点和 `/departments*` 端点；确认已有 `create_user_with_access` 单事务建用户、绑角色、绑 RLS 行为保持不变。
- [x] 2.4 从 `db/tables.py` 移除部门 4 张表与 `roles.dept_id` 的元数据定义（**不修改**历史迁移 `0003`；数据库物理变更统一放在 Task 8.1 的 `0005_simplify_core_qa_flow.py` 增量迁移中）。
- [x] 2.5 前端删除 `app/setup/`、`app/register/`、`app/pending/`、`DepartmentSwitcherModal.tsx`、`admin/DepartmentsPanel.tsx`，以及 `api.ts`/`types.ts` 中的部门、邀请码、注册、`setup` 相关方法和类型；`login/page.tsx` 去掉 `setup` 守卫和注册入口。
- [x] 2.6 删除或改写相关测试（`test_api_auth_rbac.py`、`test_api_routes.py`、`test_api_store.py`、`test_db_auth_workbench_schema.py`、`workbench-ui.test.tsx` 中的部门 / 注册 / 审批用例），补一个「无公开注册端点返回 404」和一个「建用户事务原子性」回归测试；通过全部门禁和 1.1。

## 3. Agent 内核收缩

- [x] 3.1 `core/policy.py` 收敛为单一策略与**三道刹车**（`max_steps=15`、`max_sql_retries=3`、`max_consecutive_repeats=2`、`number_grounding=True`），移除 `max_tool_errors`、`max_identical_calls`、`max_consecutive_invalid_args`，并更新 `test_core_errors_and_policy.py`。
- [x] 3.2 `agent/tools.py`：改成基于注册表的 `AgentToolExecutor`，默认注册 4 个工具；删除 `load_skill`、`ask_user`、`propose_memory` 和防篡改扫描；`run_warehouse_sql`/`run_duckdb_sql` 去掉血缘过期检查与 `replaces_obj_id`；`render_report_block` 去掉 `template_id` 分支；保留授权交集过滤与 `_hydrate_missing_table_specs`。
- [x] 3.3 `agent/prompt.py`：实现「固定前缀 + 语义资产 + 历史 + 本轮」的 `PromptComposer`，删除技能目录、偏好围栏和沙箱文案；`agent/context.py` 只保留按 `TokenCounter` 预算截断最早历史的函数。
- [x] 3.4 `agent/graph.py`：重写为 `model ⇄ tools` 两节点图，内置**三道刹车**（总步数、连续 SQL 报错且成功清零、连续一模一样规范化工具调用），循环末尾执行数字溯源钩子（1 次重写 + 兜底摘要）；删除 `_prepare_turn` 中的模式路由、偏好加载、血缘失效和 `check_answerable` 调用，以及大纲 HITL 和 `ask_user` 节点。删除 `brakes.py`（逻辑精简至 ~50 行并入循环）与 `reconcile.py`，`judge.py` 只保留数字溯源相关部分（或并入 `graph.py`）。
- [x] 3.5 `agent/state.py`、`orchestrator.py`、`__init__.py`：删除 Outline/AskUser/Preference/Lineage 相关字段和 Protocol；`AgentTurnRequest` 增加 `history`，去掉 `mode`；`run_stream` 直接 `yield` 事件，最后一条事件携带 `AgentTurnResult`；删除 `resume`/`resume_stream`；`checkpointer` 改为可选参数，默认 `None`。
- [x] 3.6 删除 `db/checkpointer.py`、`langgraph-checkpoint-postgres` 依赖（`uv lock`）和 `app.py` 中的 checkpointer 装配；`routes_chat.py` 删除 `/resume/stream` 和 `pending_interrupt_json` 写入，改为从 `chat_turns` 加载最近 N 轮作为 `history`，并用 `AgentTurnResult` 落库（不再调用 `graph.aget_state`）。
- [x] 3.7 重写 / 删减 `test_agent_orchestrator.py`、`test_agent_tools.py`、`test_agent_context_and_brakes.py`、`test_agent_judge.py`，删除 `test_db_checkpointer.py`；覆盖**三道刹车**（含连续相同调用第 3 次熔断、以及多步查表累计报错不被误杀）、未知工具、授权过滤、数字溯源重写与兜底、历史截断；`test_architecture_boundaries.py` 不改动并保持通过；通过全部门禁和 1.1。

## 4. 前端对话契约清理

- [x] 4.1 `ChatPane.tsx`、`app/page.tsx`：删除模式选择、`OutlineInterruptCard`、`AskUserInterruptCard`、`proposed_preferences`、`judge_status`/`risk_banner` 处理和 resume 调用；`api.ts`/`types.ts` 中的事件类型与后端保持一致。
- [x] 4.2 `ReportCanvas.tsx`：只保留结论 + 图表卡片 + 数据表标签页，删除快照徽章、风险横幅和导出按钮；对象数据返回 410 时提示「数据已过期，请重新提问」。
- [x] 4.3 删除 `lib/provenance.ts`、`lib/export.ts` 及其测试，同时删除 `MarkdownRenderer.tsx` 中的数字点击高亮；`WorkbenchSidebar.tsx` 删除「我的报告」标签页和偏好弹窗。
- [x] 4.4 更新 `api-sse.test.ts`、`workbench-ui.test.tsx`；通过前端门禁。

## 5. 外围模块清理与两项定点修复

- [x] 5.1 删除 `memory/preferences.py` 及偏好相关模型；`memory/lineage.py` 只保留 `record_object` 和 `get_object`；删除 `routes_workbench.py` 中的偏好端点和 `user_preferences` 表；精简 `test_memory_lineage.py`，删除 `test_memory_preferences.py`。
- [x] 5.2 删除 `semantic/skills.py`、`skills/` 目录、`skills` 表及 `SkillRegistry` 的装配；删除 `semantic/retriever.py` 中的 `check_answerable`、**仅删除零调用的孤立方法 `semantic/store.py:detect_schema_drift()`**，以及 `semantic_events` / `BusinessEvent` 的模型、表和检索扩展；**保留** `schema_fingerprint` 计算与 `draft-preview` 变更对比，并**修补 `routes_semantic.py` 的 `draft-commit`**（事务内联动将引用已漂移表的已认证指标标为 `incompatible`，在 `DraftCommitResponse` 返回受影响指标清单，于 `DraftReviewModal.tsx` 提示管理员核对并一键重新认证）；同步精简 `test_semantic_and_skills.py` 并新增 `draft-commit` 漂移联动单测。
- [x] 5.3 删除 `data/guardrails/engine.py` 中的 `validate_cached_sql` 和相关模型，以及 `data/post_gates.py` 中的 `build_zero_row_probes` 和执行器里的调用；三态可加性和防扇出保持不动；同步精简 `test_sql_guardrails.py`（只删缓存门禁用例）和 `test_post_gates.py`。
- [x] 5.4 **接上线 OTel 导出器**：在 `app.py` lifespan 中调用 `setup_telemetry()` 装配 `PostgresSpanExporter` 并注入 `AgentOrchestrator`（关闭时调用 `shutdown()`）；为语义检索、LLM 调用、SQL 护栏/数仓执行补齐 `trace_span`；在 `AgentOrchestrator._persist_audit_trace` 中（含异常退出路径）调用 `drain_spans(trace_id=...)` 将真实步骤耗时写入 `audit_traces.spans_json`（替换硬编码 `[]`）；清理 `observability/logging.py` 中确无调用的死函数；在 `test_observability.py` 和 `test_core_qa_flow.py` 中断言 `spans_json` 非空且包含关键步骤名称与耗时。
- [x] 5.5 删除 `routes_workbench.py` 中的 `/reports*`，以及 `store.py` 中的冻结快照、数字溯源持久化和快照回退；`/objects/{obj_id}/rows` 在 Parquet 缺失时返回 410 `OBJECT_EXPIRED`。
- [x] 5.6 删除 `sandbox/`、`evolution/` 目录，以及 `core/policy.py`、`core/contracts.py`、`data/storage.py` 中的沙箱死引用；通过全部门禁和 1.1。

## 6. 图表收敛到 7 种

- [x] 6.1 `core/contracts.py`：`ChartType` 只保留 `line`/`bar`/`stacked_bar`/`pie`/`dual_axis`/`kpi_card`/`table`，同步调整资格矩阵；同步 `agent/prompt.py` 中的图表说明；`test_core_contracts.py` 增加「已移除类型被拒绝」用例。
- [x] 6.2 前端 `types.ts`、`echarts-builder.ts`、`ChartCard.tsx` 删除另外 5 种图表的构建与切换逻辑；更新 `echarts-builder.test.ts`。

## 7. 管理台收口（保留已升级的 5 个模块化面板）

- [x] 7.1 后端 `routes_admin.py` 删除 `/assets/*`（与数据源和语义路由重复）并修复 N+1 查询；`routes_semantic.py` 的单条 upsert 只返回该条记录，不再调用 `export_bundle()`；确保 `GET /api/v1/admin/audit/traces` 返回完整 `spans_json`。
- [x] 7.2 前端**保留**现有模块化 `AdminConsole.tsx`（178 行壳子）及 `DatasourcesPanel.tsx`、`DraftReviewModal.tsx`、`ModelsPanel.tsx`（`0004` 模型配置池）、`SemanticCatalogPanel.tsx`（含 `pickers/` 级联选择器与全类型一键认证）；从 `AdminConsole.tsx` 与 `UsersRolesPanel.tsx` 移除部门标签页及部门控件；在 `AuditPanel.tsx` 的 Trace 列表中新增点击展开查看 `spans_json` 步骤耗时明细（步骤名、耗时 ms、状态、错误码）；非管理员访问 `/admin` 时跳转到 `/`。
- [x] 7.3 补充/更新前端测试：5 个面板均正常渲染、非管理员会被跳转、`AuditPanel` 点击 Trace 行展开显示步骤耗时明细；通过前端门禁。

## 8. 增量数据库迁移与 store 拆分

- [x] 8.1 **保留 `0001`–`0004` 不动**，新增增量清理迁移 `src/datapilot/db/migrations/versions/0005_simplify_core_qa_flow.py`（接在 `0004_llm_model_profiles` 之后），删除已废弃的表（`departments`、`department_members`、`department_invitations`、`department_table_grants`、`user_preferences`、`skills`、`semantic_events`）与废弃列（`roles.dept_id`、`chat_sessions.pending_interrupt_json` 等），并提供对称 `downgrade()`；在本地 PG 执行 `uv run alembic upgrade head` 确认原有数据源、模型配置池和语义资产无损保留；更新 `test_db_auth_workbench_schema.py`（最新 head 断言更新为 `0005_simplify_core_qa_flow` + 离线 SQL 往返验证）与 `test_db_layer.py`。
- [x] 8.2 把 `api/store.py` 拆成 `auth_store.py`、`rbac_store.py`、`chat_store.py`，并去掉 `if self._engine is None` 内存分支；API 单测改用小型 Fake（`tests/unit/fake_store.py`），PG 行为由 `tests/integration/` 覆盖。

## 9. 文档、门禁与端到端验收

- [x] 9.1 更新 `docs/06`（各层落地现状表）、`docs/07`（ADR-01 部门 / 注册、ADR-03 DuckDB 保留理由、ADR-06 内核与子体、ADR-07 压缩与偏好、ADR-08 沙箱与图表种类）、`docs/08`（项目结构与依赖）；经用户确认后更新 `AGENTS.md` 4.1 和 4.2 节。
- [x] 9.2 精简 `tests/integration/test_agent_e2e.py` 和 `test_api_e2e.py`（删除 Judge / HITL / 部门相关断言），新增实库主链路用例（含校验非空 `audit_traces.spans_json`）；在本地 PG17 和测试数仓上跑通。
- [x] 9.3 跑通全部离线门禁和前端门禁；启动独立只读子 Agent，用 `ocr delegate preview` + `ocr delegate rule` 做审查，修完所有 High/Critical 问题。
- [ ] 9.4 手工走查一遍：`.env` 管理员登录 → 在模型配置池配置模型 → 扫描预览并提交语义表（顺手验证漂移表触发指标提示）→ 建用户和角色（无部门选项）→ 提问 → 看到 SQL、图表和结论 → 在管理台审计页展开 Trace 查看步骤耗时 → 刷新后在历史会话中复现。
- [x] 9.5 核对已完成的 `platform-governance-console`、`governance-ux-and-model-registry`、`tianji-evals-and-semantic-pack` 状态（已全部以 `--skip-specs` 归档，避免覆盖 `simplify-to-core-qa-flow` 精简后的主规范）。
