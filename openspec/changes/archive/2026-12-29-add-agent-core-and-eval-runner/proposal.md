# Proposal

## Why

DataPilot 已完成语义层（Layer 1）、五道 SQL AST 护栏与安全执行器（Layer 2）、14 表 189 万行 MySQL 测试数仓、统一 `investment_analysis` 语义资产包以及严格隔离的 44 题双集评测快照，但尚缺乏真正能端到端问数、防数字幻觉并客观跑分的能力。按 `docs/12-agent-layer-design-and-qa.md` 定稿的 4 阶段路线图，先落地 **Spec A（Fast Path 最小问数闭环 + 44 题实库跑分器）**，才能拿到真实基准分、`fixed/broke` 翻转账本与分环节归因，为后续叠加 DuckDB、可视化工作台和深度报告提供可靠基准。

## What Changes

- **跨期契约与 `additivity` 四层透传（`core/` 与 `data/guardrails/`）**：在 `core/` 定义极薄且符合依赖白名单的共享契约（`Additivity`、`ColumnSourceKind`、`GuardrailLane`、`ColumnDisplayMeta`、`DataObjectMeta`、`ChatMessage`、`AgentEvent` 与 `SessionStore` 协议），由 `data/guardrails/models.py` 向后兼容再导出；在 `data/guardrails/` 补齐 `ColumnDisplayMeta.additivity` 的 4 层确定性透传（官方指标 -> 物理列 -> SQL AST 静态推断 -> 保守 `None`）。
- **统一 OpenAI 兼容对话模型网关（`llm/`）**：基于已安装的 `AsyncOpenAI` 实现薄对话客户端与环境变量驱动的 `ModelRouter`（主模型承担 `reasoning`，可选 `FAST` / `JUDGE` 未配时自动回落主模型），内置标准库指数退避重试（429/5xx/临时网络抖动）、API Key 脱敏、跨厂商小差异清洗与真实 `usage.prompt_tokens` 透传（不引入 `tenacity` 或 `tiktoken` 等新依赖）。
- **纯业务无关 Agent 编排内核（`agent/`）**：严格遵守 `agent/` 禁止直连 DB/数仓/FastAPI 的架构红线，实现极简异步 `while` 循环（不引入 LangGraph）、`reconcile_dangling_tool_calls()` 悬挂工具 `interrupted` 归一防 HTTP 400、5 类外置硬刹车（`FastPolicy`: `max_steps=12`, `max_sql_retries=3`）、约 60% 水位零成本旧工具输出折叠、纯工具驱动 Agentic RAG 的 4 个只读原子工具（`retrieve_context` / `expand_table` / `find_join_paths` / `run_warehouse_sql`）与增量视野白名单（`GuardrailContext`），以及语义感知 0-Token `answer_numbers` 数字溯源核查（严格遵循三态可加性、>50 行 `O(N)` 配对、0 次查库放行检索口径常量、打回自纠 1 次与二次确定性降级）。
- **三层分离薄接入与统一 CLI（`api/` 与 `pyproject.toml`）**：保持「接口定义（`api/`）-> 业务逻辑（`agent/`、`llm/`、`semantic/retriever.py`）-> 数据操作（`db/`、`semantic/*_store.py`、`data/`）」严格分层；复用 `api/deps.py` 共享服务装配，新增 `POST /api/v1/agent/ask` 同步联调接口与正式 CLI 命令 `uv run datapilot ask`（`pyproject.toml` 注册 `[project.scripts]` `datapilot = "datapilot.api.cli:main"`，不影响既有 `python -m datapilot.api` 启动服务）。API 与 CLI 统一执行 Fail-Closed 默认权限（`rls_bypass=False`、`can_view_confidential=False`、`can_view_masked=True`），支持 `--rls` / `--rls-bypass` 与可选 `--reference-date`。
- **44 题实库评测执行器（`src/datapilot/evals/` 与 `tests/eval/`）**：提供 CLI `uv run python -m datapilot.evals run`（默认仅跑 `dev_tuning`，`heldout_golden` 必须显式指定；支持 `--repeat` 测 `pass^k` 与 `--baseline` 生成 `fixed/broke` 翻转账本）和 `pytest -m eval` 薄封装；现场实跑并缓存 `gold_sql` 完整结果集，覆盖 Retrieval、L2 红队（含真 MySQL `EXPLAIN` >10 万行拦截与按 `tags` 驱动的端到端拒答验证）与 L1 EX 容差比对（标准列一对一全命中、允许顺手多带辅助列、断言 0-Token 通过），输出分环节归因、`.eval_runs/` 本地落盘与 5% API 异常率 `INVALID_RUN` 健康门禁。

## Capabilities

### New Capabilities

- `agent-core-and-llm-gateway`: 提供零外部重型框架的 `core/` 跨期共享契约、OpenAI 兼容薄模型网关与 `ModelRouter`、纯业务无关 Agent 异步编排循环、4 个只读原子工具与增量视野白名单（`GuardrailContext`）、语义感知 0-Token 数字防幻觉门禁，以及三层分离的 `POST /api/v1/agent/ask` 与 `uv run datapilot ask` 接入能力。
- `live-eval-runner`: 提供严格隔离 `dev_tuning` / `heldout_golden` 的 44 题实库评测执行器（CLI 与 `pytest -m eval`）、Retrieval / L2 红队（含实库 `EXPLAIN` 与端到端拒答）/ L1 EX 容差判分、分环节归因、`pass^k` 重复稳定性测试、`.eval_runs/` 账本落盘、`fixed/broke` 翻转对比与 5% API 异常健康门禁。

### Modified Capabilities

- `sql-guardrails-and-translator`: 扩展 Gate 3 前厅翻译器输出契约，在 `ColumnDisplayMeta` 中新增并按 4 层确定性链条（官方指标 -> 物理列 -> SQL AST 表达式推断 -> 保守 `None`）透传 `additivity` 字段，支撑下游 0-Token 数字核查与后续 DuckDB / 图表资格矩阵。

## Impact

- **新增模块/文件**：`src/datapilot/core/contracts.py`、`src/datapilot/llm/chat.py`、`src/datapilot/agent/`（循环、策略、预算、工具、0-Token 核查、提示词）、`src/datapilot/api/routes/agent.py`、`src/datapilot/api/cli.py`、`src/datapilot/evals/`、`tests/eval/test_investment_analysis_eval.py` 及对应离线单元测试。
- **修改现有文件**：`src/datapilot/data/guardrails/`（`_ast_common.py`、`models.py`、`sql_guardrail.py`、`translator.py`）、`src/datapilot/api/deps.py`、`src/datapilot/api/app.py`、`src/datapilot/api/schemas.py`、`pyproject.toml`（仅新增 `[project.scripts]` 入口，**零新增第三方依赖**）、`.gitignore`（忽略 `.eval_runs/`）及 `docs/12-agent-layer-design-and-qa.md`（同步 CLI 命令名 `uv run datapilot ask`）。
- **风险分级**：触及 `src/datapilot/agent/`、`src/datapilot/data/guardrails/`、`pyproject.toml`，按 `.github/risk-rules.json` 属 **`risk:red`**，实现阶段须先过 `uv run python scripts/verify.py` 全绿，再按需做独立语义评审与实库基线验证。
- **Non-Goals（明确不在本次范围）**：
  - 不包含 Spec B（不可变 Zstd Parquet 外置、瞬时 `:memory:` DuckDB、空结果三级探针、PG 多轮持久化 `SessionStore`、~80% 第 2 级摘要压缩）；
  - 不包含 Spec C（`ChartSpec`、`skills/` 模板、SSE 流式接口 `/ask/stream`、Web 双栏工作台）；
  - 不包含 Spec D（`DeepPolicy`、`ask_user` / `waiting_user`、`propose_memory`、独立 `Self-Judge`、可插拔 `IntentRouter`/Jev、PG 审计表与 L3 评测）；
  - 不引入 LangGraph、`tiktoken`、`tenacity` 等任何新第三方包；严禁盯着 `heldout_golden` 错题调优刷分。
