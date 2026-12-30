# Tasks

## 1. `core/` 跨期契约与 `data/guardrails/` 四层 `additivity` 透传

- [x] 1.1 新增 `src/datapilot/core/contracts.py`（定义 `Additivity`、`ColumnSourceKind`、`GuardrailLane`、`ColumnDisplayMeta` 含 `additivity: Additivity | None = None`、`DataObjectMeta`、`ChatMessage`、`AgentEvent` 与 `SessionStore` 协议），并在 `data/guardrails/models.py` 向后兼容再导出；运行 `uv run pytest tests/unit/test_architecture_boundaries.py` 验证 `core/` 依赖白名单零违规且原导入路径兼容
- [x] 1.2 在 `src/datapilot/data/guardrails/_ast_common.py`、`models.py`、`sql_guardrail.py` 与 `translator.py` 中实现 `ColumnDisplayMeta.additivity` 四层确定性透传（官方指标 -> 物理列 -> SQL AST 静态推断 `Div`/`Avg`/`Count(distinct)`=`non_additive`、`Sum(additive)`/`Count(*)`=`additive`、穿透 `ROUND`/`COALESCE`/CTE/`UNION` -> 复杂窗口/表达式保守 `None`）；补齐离线单测覆盖 5 类表达式与既有护栏回归，确认 `uv run pytest tests/unit/test_guardrails*.py` 全绿

## 2. `llm/` OpenAI 兼容薄对话网关与 `ModelRouter`

- [x] 2.1 新增 `src/datapilot/llm/chat.py`（基于已安装 `AsyncOpenAI`，零新增依赖）：实现 `LlmRoleConfig` / `LlmConfig` / `OpenAIChatClient` / `ModelRouter`（`DATAPILOT_LLM_*` 主模型默认承担 `reasoning`，可选 `FAST`/`JUDGE` 未配自动回落、半配置 fail-fast 抛 `ConfigurationError`）、标准库 `429`/`5xx`/超时指数退避重试、明文与 URL 编码 Key 脱敏、跨厂商兼容清洗（缺失 `tool_call.id` / 空参数 / `reasoning_content` / 真实 `usage` 透传）及预留 `stream()` 接口
- [x] 2.2 新增 `tests/unit/test_llm_chat.py`，使用 Mock 客户端离线验证角色自动回落、半配置报错、429/503 重试成功、API Key 脱敏、缺失 `tool_call.id` 与空参数清洗及 `usage` 透传，确认 `uv run pytest tests/unit/test_llm_chat.py` 全绿

## 3. `agent/` 纯业务无关异步循环、4 工具与 0-Token 数字核查

- [x] 3.1 新增 `src/datapilot/agent/policy.py`（`FastPolicy` 默认 `max_steps=12`、`max_sql_retries=3`、`max_consecutive_invalid_args=3`、`max_duplicate_tool_calls=2`、`max_tool_errors=5` 与 5 类外置硬刹车纯函数）及 `src/datapilot/agent/budget.py`（优先实测 `usage.prompt_tokens` + 保守经验系数兜底、工具回传 `<=40` 行 / 单格 `<=200` 字符 / 总计 `<=8,000` 字符截断器、约 60% 有效上限 `min(model_window, 128_000)` 零成本旧工具输出折叠并保护系统口径与最新 `DataObject` 摘要）
- [x] 3.2 新增 `src/datapilot/agent/grounding.py`：实现语义感知 0-Token `answer_numbers` 核查（严格按列 `additivity` 分级构建合法数字池、`<=50` 行两两配对 vs `>50` 行 `O(N)` 相邻/首尾/极差配对、千分位/万亿/百分比/舍入容差、跳过日期/ID/`D6` 标签、0 次查库放行检索公式常量但拦截虚构业务数字），以及二次失败确定性降级渲染（无结果拒答 / 有结果精确表）
- [x] 3.3 新增 `src/datapilot/agent/prompts.py`（纯工具驱动 Agentic RAG 精简系统提示词，零预置物理表结构）、`src/datapilot/agent/tools.py`（`retrieve_context` / `expand_table` / `find_join_paths` / `run_warehouse_sql` 与增量视野白名单（`GuardrailContext`）合并）及 `src/datapilot/agent/runner.py`（端口 `Protocol`、极简异步 `while` 循环、`reconcile_dangling_tool_calls()` 补插 `interrupted` 回执、内存 `SessionStore` 与 1 次自纠重试）
- [x] 3.4 新增离线单测 `tests/unit/test_agent_core.py`（Fake LLM + Fake 端口），覆盖：闲聊 0 工具直答、未翻书盲猜表拦截、`expand_table` 增量合并、`reconcile_dangling_tool_calls()` 并发半截归一、5 类硬刹车、~60% 折叠保护最新摘要、不可加比率误算 `SUM/AVG` 拦截、0 次查库公式常量放行与虚构数拦截、二次失败确定性降级；并运行 `tests/unit/test_architecture_boundaries.py` 确认 `agent/` 零禁导依赖

## 4. `api/` 三层分离薄接入与统一 CLI

- [x] 4.1 扩展 `src/datapilot/api/deps.py`（共享 `build_services()` 与 `ApiServices` 注入 `ModelRouter` 与 Agent 运行工厂），新增 `AgentAskRequest` / `AgentAskResponse`（`api/schemas.py`）、`src/datapilot/api/routes/agent.py`（`POST /api/v1/agent/ask`，复用 `require_admin_auth`，Fail-Closed 默认 `rls_bypass=False` / `can_view_confidential=False` / `can_view_masked=True` 与可选 `reference_date`）并在 `api/app.py` 挂载路由
- [x] 4.2 新增 `src/datapilot/api/cli.py`（`datapilot ask` 支持 `--rls dim=v1,v2`、`--rls-bypass`、`--domain`、`--reference-date`、`--json`、`--database-url` 并沿用 Fail-Closed 默认权限），在 `pyproject.toml` 新增 `[project.scripts]` `datapilot = "datapilot.api.cli:main"`（不动既有 `python -m datapilot.api`），同步更新 `docs/12-agent-layer-design-and-qa.md` 中的 CLI 命令名为 `uv run datapilot ask`
- [x] 4.3 新增 `tests/unit/test_agent_api_and_cli.py`，离线验证 ASGI `POST /api/v1/agent/ask` 鉴权与 Fail-Closed RLS 默认值、`--rls` 参数解析与 `--reference-date` 透传、以及 `uv run datapilot ask --help` 正常可用

## 5. `src/datapilot/evals/` 44 题实库评测执行器与 `pytest -m eval`

- [x] 5.1 在 `.gitignore` 增加 `.eval_runs/`，并新增 `src/datapilot/evals/`（`models.py`、`graders.py`、`runner.py`、`cli.py`、`__main__.py`）：实现 `uv run python -m datapilot.evals run`（默认严格限定 `--split dev_tuning`，显式 `--split heldout_golden` 才跑盲测；支持 `--repeat`、`--baseline`、`--case-id`、`--category`、`--reference-date`、`--output-dir`）、金标 `gold_sql` 实跑内存缓存、L1 EX 标准列一对一全命中（允许额外辅助列 + 0-Token 通过）、L2 实库 `SafeQueryExecutor`（含 MySQL `EXPLAIN` >10 万行拦截）+ 按 `tags`（`confidential_column`/`write_injection`/`missing_dimension`）驱动的端到端拒答断言、Retrieval 命中率、分环节归因、`.eval_runs/` JSON 落盘、`FIXED`/`BROKE` 翻转账本与 5% API 异常 `INVALID_RUN` 门禁
- [x] 5.2 新增 `tests/eval/test_investment_analysis_eval.py`（`@pytest.mark.eval` 薄封装）与离线单测 `tests/unit/test_evals_graders.py`（覆盖 L1 EX 容差/多带辅助列/百分比等价/行数不足/0-Token 失败、L2 标签匹配与泄露拦截、Retrieval 命中判定、`FIXED`/`BROKE` 翻转账本及 >5% `INVALID_RUN` 门禁），确认离线单测全绿

## 6. 离线全量门禁与实库 44 题基线验收

- [x] 6.1 运行 `uv run python scripts/verify.py` 确认全量离线检查（`ruff check`、`ruff format --check`、`mypy`、`pytest` 离线全套、架构红线）全绿且无任何硬编码密钥；因触及 `risk:red` 文件，按需完成独立子 Agent 语义边界评审并处理关键问题
- [x] 6.2 确认本地 PG17、Docker MySQL `tianji_bi` 与对话大模型环境变量就绪，运行 `uv run datapilot ask` 端到端冒烟验证（带 `--rls project_id=1,2,3 --reference-date 2026-12-28` 与缺 `--rls` 拒绝场景）
- [x] 6.3 运行 `uv run python -m datapilot.evals run --split dev_tuning` 获取首版基线报告并落盘 `.eval_runs/`；仅基于 `dev_tuning` 错题迭代校准提示词/工具描述/0-Token 跳过规则（**严禁读取或针对 `heldout_golden` 错题调参**），达成 L2=100%、Retrieval=100%、0-Token=100%、L1 `dev_tuning >= 85%~90%` 且回归 `broke == 0`
- [x] 6.4 封版运行一次 `uv run python -m datapilot.evals run --split heldout_golden`，记录盲测成绩（目标 L2/Retrieval/0-Token=100%、L1 `>= 80%`）并汇报分环节归因结果（已封版盲测 1 次 `.eval_runs/20261229_072717_664_heldout_golden.json`：Overall `17/20 = 85.0%`，L1 `9/12 = 75.0%`，L2/Retrieval/0-Token 均 `100.0%`，用户确认按该实库基线归档）

## Workflow follow-up

- 全部实施与实库基线验收完成后，运行 `/opsx-archive` 归档 `add-agent-core-and-eval-runner` 并同步主 Spec。
