# DataPilot 自动化测试与分级代码审查体系

> **设计目标**：让自动化测试与本地 OpenCodeReview 委托审查前置过滤掉 **80%+ 的格式、类型、依赖越界、常规 Bug 与低风险改动**，使人类审查精力 100% 聚焦在 **15%~20% 的红区高风险核心业务逻辑**，且**全程零第三方审查 API Key 成本**。

---

## 一、四层自动过滤漏斗

| 过滤层级 | 运行位置与工具 | 拦截什么问题 | 人类参与度 |
| :--- | :--- | :--- | :---: |
| **第 1 层：静态与架构红线** | 本地 + 云端 [ci.yml](../.github/workflows/ci.yml)：`ruff`、`mypy`、`gitleaks`、`actionlint`、`docker-check` + [test_architecture_boundaries.py](../tests/unit/test_architecture_boundaries.py)（另 `web/` 本地执行 `eslint`/`tsc`/`build`，待接入云端 CI；发布线见 [cd.yml](../.github/workflows/cd.yml)） | 代码格式、类型错误、密钥泄露、镜像构建、模块跨层非法 `import` 与 `guardrails/` 引擎分支特判 | **0 人工**（CI 自动打回） |
| **第 2 层：多类自动化测试** | 本地 + 云端 CI：后端 `tests/unit/`（26 份单测 + smoke）、前端 `web/` Vitest（5 份单测，目前本地运行）；按需手动跑 `tests/integration/`（4 份实库 e2e）；L3 `evals/` 正在重构 | SQL 护栏红队、Parquet+DuckDB、ChartSpec 防 XSS、Agent 硬刹车、Auth/RBAC/API、前端渲染与溯源、真实 PG/MySQL/Doris 闭环 | **0 人工**（机器实跑验证） |
| **第 3 层：AI 本地委托初审** | 本地开发机：**OpenCodeReview Delegation 模式**（`ocr delegate` + [.opencodereview/rule.json](../.opencodereview/rule.json)）+ **独立只读子 Agent** | 由主 Agent 跑 `ocr` 确定性选文件并拉取规则，再**派发独立只读子 Agent 审查**（防自写自审盲区），揪出空指针、连接泄漏、RLS 漏分支、吞异常、硬编码业务规则 | **先由 Agent 修完高危，人仅复核摘要** |
| **第 4 层：PR 风险红黄绿分区** | 云端 CI：[pr-risk-triage.yml](../.github/workflows/pr-risk-triage.yml) | 自动将每次 PR 改动文件分为红/黄/绿三区并贴标签（`risk:red`/`yellow`/`green`），超 400 行提醒拆单 | **只逐行看红区** |

---

## 二、人类审查「红 / 黄 / 绿」三区分工

每次打开 PR，直接看机器人置顶的 **《PR 人工审查分级指引》** 评论：

- **🔴 红区（必须逐行审）**：
  - `src/datapilot/data/guardrails/`（只读、子查询包裹 RLS、分区裁剪、三态可加性与扇出）
  - `src/datapilot/data/adapters/` 与沙箱相关模块（生产 Doris/MySQL 连接、超时与隔离边界）
  - `src/datapilot/core/security`（鉴权、RBAC、数据源密码加密）
  - `src/datapilot/agent/`（核心循环、硬刹车、策略路由、断点恢复）
  - `src/datapilot/db/`（Schema 迁移与连接池）、`.github/workflows/`、`Dockerfile`、`pyproject.toml`
- **🟡 黄区（抽查接口签名 + 只看 OCR 标出的重点行）**：
  - `src/datapilot/semantic/`、`memory/`、`llm/`、`observability/`、`evolution/`、`api/`、`skills/`、`sandbox/`、`evals/`
- **🟢 绿区（CI 全绿 + 本地 OCR 无高危告警，仅扫摘要即可放行）**：
  - `tests/`、`docs/`、`web/`、`deploy/`、`AGENTS.md`、`README.md`、`.opencodereview/` 等常规测试、文档与页面样式改动

> **已知待收紧提示**：当前 [pr-risk-triage.yml](../.github/workflows/pr-risk-triage.yml) 尚未将 `core/{contracts,policy}.py`、`api/{auth,rbac,deps}.py`、`sandbox/` 纳入红区，且将 `web/`（含防 XSS 渲染器与同源 Cookie 代理）与 `.opencodereview/` 整体归为绿区——已列入 [11-datapilot-architecture-audit-and-fix-backlog.md](./11-datapilot-architecture-audit-and-fix-backlog.md) 待同步收紧。

---

## 三、自动化测试已落地清单（2026-12-20 实况）

1. **L1 后端离线单测（`tests/unit/` 共 26 个测试文件 + `tests/test_smoke.py`，CI 每次 PR 必跑）**
   - **架构红线与契约**：`test_architecture_boundaries.py`（AST 校验模块依赖铁律、`core/` 白名单与 `data/guardrails/` 禁写引擎名特判）、`test_core_contracts.py`、`test_core_errors_and_policy.py`、`test_core_security.py`；
   - **Layer 2 执行与护栏**：`test_sql_guardrails.py`（真实 `sqlglot` AST 红队集）、`test_warehouse_adapters.py`、`test_parquet_duckdb.py`（`tmp_path` 真跑 Parquet 与瞬时 DuckDB）、`test_post_gates.py`、`test_data_executor.py`、`test_test_warehouse_fixtures.py`；
   - **Layer 1 / 4 / LLM / Memory**：`test_db_layer.py`、`test_db_auth_workbench_schema.py`、`test_db_checkpointer.py`、`test_llm_router.py`、`test_semantic_and_skills.py`、`test_memory_lineage.py`、`test_memory_preferences.py`、`test_observability.py`；
   - **Layer 3 Agent 内核（边界 Mock LLM）**：`test_agent_context_and_brakes.py`（6+1 硬刹车与 60% 三级压缩）、`test_agent_tools.py`、`test_agent_judge.py`、`test_agent_orchestrator.py`（含悬挂 `tool_calls` 归一与 HITL 恢复）；
   - **Layer 7 API 与认证**：`test_api_auth_rbac.py`、`test_api_routes.py`、`test_api_store.py`；
   - **评测集结构校验**：`test_eval_datasets.py`（当前因 `evals/` 重建清理待同步修复，见 `docs/11`）。
2. **L1 前端单元测试（`web/src/**/__tests__/` 共 5 个 Vitest 文件，当前本地运行，待接入 CI）**
   - `echarts-builder.test.ts`（12 类图表构建与资格矩阵防呆）、`export.test.ts`（PNG/UTF-8 BOM CSV/MD 导出与防公式注入）、`provenance.test.ts`（数字溯源匹配）、`api-sse.test.ts`（SSE 解析与中断恢复）、`workbench-ui.test.tsx`。
3. **L2 实库集成测试（`tests/integration/` 共 4 个 e2e 文件，标记 `@pytest.mark.integration`）**
   - 对接本地 Docker PostgreSQL 17（`pgvector`）+ `deploy/test-warehouse/`（MySQL 8.2 + Doris 3.0）：`test_data_layer_live.py`、`test_foundation_e2e.py`、`test_agent_e2e.py`、`test_api_e2e.py`。
4. **L3 业务黄金回归集（`evals/`，`pytest -m eval` · 重建中）**
   - 严格区分 `dev_tuning` 与 `heldout_golden`，模块化题库与自动化 `fixed / broke` 翻转账本执行器（`scripts/run_evals.py`）正在 `tianji-evals-and-semantic-pack` 中重建。

---

## 四、本地 OpenCodeReview 委托模式（Delegation Mode）使用指南

**零外部 API Key、零额外付费**：`ocr` CLI 仅负责确定性筛选待审文件与匹配 [.opencodereview/rule.json](../.opencodereview/rule.json) 规则，实际推理直接复用你正在使用的 Coding Agent（Google Antigravity / Claude Code / Cursor 等）。

### 4.1 一次性安装（需 Node.js >= 18、Git >= 2.41）

```bash
# 1. 安装 ocr CLI
npm install -g @alibaba-group/open-code-review

# 2. 安装官方委托模式 Skill（安装交互中勾选 open-code-review-delegate）
npx skills add alibaba/open-code-review
```

### 4.2 每次提交 / 提 PR 前标准动作

1. **主 Agent 拉取待审清单与匹配规则**（直接说：“用 `ocr` 委托模式审查当前改动 / 审查相对 `master` 的改动”），主 Agent 按 `ocr` 管道运行：
   ```bash
   # 确定性列出本次待审文件（工作区或相对 master）
   ocr delegate preview --format json
   ocr delegate preview --format json --from master

   # 按路径精准拉取 .opencodereview/rule.json 匹配到的审查规则
   ocr delegate rule --format json <待审文件路径...>
   ```
2. **启动独立只读子 Agent 审查（强制防自写自审盲区，见 [AGENTS.md](../AGENTS.md) §6.3）**：主 Agent 必须派生一个**独立的只读子 Agent**，传入改动文件/diff 与 `ocr` 匹配的规则清单，由子 Agent 独立审查并输出问题分级报告；
3. **先修再交人审**：主 Agent 根据子 Agent 报告修复全部 High/Critical 级问题，并跑通全部本地离线门禁（后端 `ruff` / `mypy` / `pytest`，前端改动同步跑 `pnpm lint` / `typecheck` / `test` / `build`）；
4. **推送提 PR**：云端 CI 自动跑确定性测试 + `pr-risk-triage.yml` 生成红黄绿清单，你只需逐行审查红区文件即可。
