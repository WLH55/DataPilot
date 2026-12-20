# DataPilot 架构对账缺口与待修复清单（2026-12-20）

> **生成背景**：对标 21 份已归档 OpenSpec（`openspec/specs/`）、MVP Steps 1–4 实装代码与架构文档（`docs/06`–`docs/10`）做全量对账后，已完成架构文档同步；本清单专门沉淀**不应通过改弱架构文档来掩盖的真实代码、安全与工程缺口**，便于逐项评审和排期修复。  
> **对账基线**：commit `e26d94c` + 当前工作区状态（含两份未归档变更 `platform-governance-console` 与 `tianji-evals-and-semantic-pack`）。

---

## P0：阻断级（会导致 CI 直接失败）

### [ ] P0-1：`evals/` 暂存删除导致默认离线 `pytest` 断链
- **影响**：当前 git 暂存区已删除 `evals/README.md` 与 `evals/datasets/{dev_tuning,heldout_golden}/*.jsonl`（共 11 个文件，系为 `tianji-evals-and-semantic-pack` 重建清场），但 [tests/unit/test_eval_datasets.py](../tests/unit/test_eval_datasets.py#L188-L190) 未打 `@pytest.mark.eval` 标记，会在默认离线门禁 `uv run pytest -m "not eval and not integration"` 中硬断言上述 10 个 `.jsonl` 文件存在，直接导致离线单测与 CI 失败。
- **建议修复**：
  - 方案 A（推荐）：尽快推进 `tianji-evals-and-semantic-pack` 落齐新版模块化评测集，并同步更新 `test_eval_datasets.py` 校验新目录结构；
  - 方案 B（临时止血）：若近期先提交其他改动，先恢复 `evals/` 暂存删除或让 `test_eval_datasets.py` 在 `tianji-evals-and-semantic-pack` 落地前同步适配。
- **验收标准**：`uv run pytest -m "not eval and not integration"` 全绿通过。

---

## P1：安全与口径红线（建议高优修复）

### [ ] P1-1：`semantic_fewshots` 允许检索未认证的 `draft` 样本
- **影响**：[src/datapilot/semantic/retriever.py](../src/datapilot/semantic/retriever.py#L54) 定义 `_ACTIVE_CATALOG_STATUSES = ("certified", "draft")`，并在第 `423`、`602` 行同样套用于 `semantic_fewshots` 检索。表/列/术语/指标检索 `draft` 是有意支撑 DDL 冷启动可用，但 **Few-shot SQL 混入未审核草稿违背“仅 `certified` 黄金 Few-shot 进入检索”红线**（[docs/06](./06-datapilot-architecture-design.md)、[ADR-09](./07-datapilot-architecture-decisions.md)），可能把未经业务确认的错误 SQL 注入 Prompt 污染后续回答。
- **建议修复**：将 `semantic_fewshots` 查询过滤收紧为 `status == "certified"`（与表/列/指标的 `_ACTIVE_CATALOG_STATUSES` 分离），并补充离线单测验证 `draft` Few-shot 不会被召回。
- **验收标准**：`tests/unit/test_semantic_and_skills.py` 新增回归用例通过，仅 `certified` Few-shot 可被检索返回。

### [ ] P1-2：表结构指纹漂移未联动失效 `semantic_fewshots`
- **影响**：当已认证表的底层列发生增删改类型时，[src/datapilot/semantic/store.py](../src/datapilot/semantic/store.py#L237-L256) 的 `_mark_affected_metrics_incompatible()`（调用点见第 `328-330`、`1002-1008` 行）只把 `semantic_tables` 与 `semantic_metrics` 置为 `incompatible`，**未把 `referenced_tables` 包含该表的 `semantic_fewshots` 同步置为 `incompatible`**，导致结构变化后旧 Few-shot 仍持续被召回误导 SQL 生成。
- **建议修复**：在同一漂移事务中查询 `semantic_fewshots.referenced_tables` 包含漂移表 FQN 的记录，统一标为 `incompatible`（并记录漂移原因），补充单测覆盖表漂移后关联指标与 Few-shot 同步失效。
- **验收标准**：表漂移测试中，`semantic_tables`、`semantic_metrics` 与关联 `semantic_fewshots` 全部联动变为 `incompatible`。

### [ ] P1-3：`pr-risk-triage.yml` 红/绿区路径配置存在安全盲区
- **影响**：对比 [.github/workflows/pr-risk-triage.yml](../.github/workflows/pr-risk-triage.yml#L38-L57) 与 [.opencodereview/rule.json](../.opencodereview/rule.json#L14-L16) 及 Step 4 新增代码，存在 4 处错位：
  1. `core/` 仅匹配了 `core/security`，导致含 `ChartSpec` 防 XSS 契约的 `core/contracts.py` 与硬刹车阈值 `core/policy.py` 掉入黄区（而 `.opencodereview/rule.json` 已将整个 `src/datapilot/core/**/*.py` 划为红区）；
  2. Step 4 新增高危认证/鉴权代码 `src/datapilot/api/auth.py`、`api/rbac.py`、`api/deps.py` 掉入黄区；
  3. 顶层 `sandbox/` 与 `uv.lock` 未纳入红区；
  4. `web/`（含 `echarts-builder.ts` 防 XSS 渲染器与 `app/api/[...path]/route.ts` Cookie 透传代理）以及 `.opencodereview/`（安全审查规则本身）被全量划入免逐行审的**绿区**。
- **建议修复**：
  - 红区补充：`^src/datapilot/core/`、`^src/datapilot/api/(auth|rbac|deps)\.py$`、`^sandbox/`、`^\.opencodereview/`、`^web/src/lib/echarts-builder\.ts$`、`^web/src/app/api/`；
  - 将 `.opencodereview/` 移出绿区；前端安全核心路径命中红区优先于 `^web/` 绿区（`RED_PATTERNS` 判定顺序已优先于 `GREEN_PATTERNS`）。
- **验收标准**：`actionlint` 通过，且上述敏感路径改动在 PR 中稳定命中 `risk:red`。

### [ ] P1-4：`web/` 前端工程尚未接入 CI 门禁与 Dependabot
- **影响**：[web/package.json](../web/package.json#L7-L11) 已有 `lint` / `typecheck` / `test`（5 组 Vitest 单测）/ `build`，但 [.github/workflows/ci.yml](../.github/workflows/ci.yml#L18-L100) 仅运行 Python 门禁，[.github/dependabot.yml](../.github/dependabot.yml) 也未监控 `/web` 依赖；叠加 `web/` 在 `pr-risk-triage.yml` 里处于绿区，前端回归与依赖漏洞目前缺少自动化拦截。
- **建议修复**：
  - 在 `ci.yml` 增加 `web-quality` job（Node 22 + `pnpm install --frozen-lockfile` + `pnpm lint` + `pnpm typecheck` + `pnpm test` + `pnpm build`，可按需启用 pnpm cache）；
  - 在 `dependabot.yml` 增加 `/web` 的 `npm` 生态周检。
- **验收标准**：CI 中 `web-quality` 与 `actionlint` 全部绿灯。

### [ ] P1-5：指标级 `default_filters` 尚未接入 SQL 护栏校验
- **影响**：[src/datapilot/db/tables.py](../src/datapilot/db/tables.py#L186) 定义了 `semantic_metrics.default_filters`（对应文档要求“检查认证指标必带过滤条件，如 `is_sandbox = 0`”），但 [src/datapilot/data/guardrails/engine.py](../src/datapilot/data/guardrails/engine.py#L984-L1023) 目前仅检查表级 `TableGuardrailSpec.required_filters`，未在护栏层校验或透传指标级必带过滤条件。
- **建议修复**：评估在 `GuardrailContext` 中补充指标/表合并的 `required_filters` 注入机制（或由 `semantic` 检索出指标后将对应表的必带过滤条件并入 `TableGuardrailSpec.required_filters`），避免 AI 漏加 `is_sandbox = 0` 等业务口径过滤。
- **验收标准**：查询带有 `default_filters` 的认证指标但漏写过滤条件时，护栏给出确定性可恢复报错并引导 AI 补全。

---

## P2：工程部署、架构边界与完整度补强

### [ ] P2-1：`Dockerfile` 仍为 Phase 1 占位启动命令且未打包 `skills/`
- **影响**：
  1. [Dockerfile](../Dockerfile#L28) 的 `CMD` 仍是打印版本号的占位 Python 命令，未切换为 `uvicorn datapilot.api.app:create_app --factory`；
  2. 运行镜像未 `COPY skills/ ./skills/`，且 [src/datapilot/api/app.py](../src/datapilot/api/app.py#L54) 用 `Path(__file__).resolve().parents[3] / "skills"` 定位内置技能，在 `uv sync --no-editable` 安装进 `site-packages` 后路径会失效；
  3. 尚无前端独立 `web/Dockerfile`（若需要容器化部署）。
- **建议修复**：在 `Dockerfile` 中显式拷贝 `skills/`、支持通过环境变量 `DATAPILOT_SKILLS_DIR`（默认兼容源码树与容器工作目录 `/app/skills`）定位内置技能，并将默认启动命令改为 `uvicorn`。
- **验收标准**：`docker build` 后启动容器访问 `/healthz` 返回 200，且 `SkillRegistry` 成功加载 4 套图表 + 3 套分析内置 Skill。

### [ ] P2-2：`db/datasources.py` 存在轻微反向依赖（`db/` → `data/`）
- **影响**：[src/datapilot/db/datasources.py](../src/datapilot/db/datasources.py#L17) 导入了 `datapilot.data.adapters.base.WarehouseConnectionConfig`，造成 `db/` 反向依赖 `data/`（其余模块均严格遵守单向分层，且 `data/` 做到仅依赖 `core/`）。目前无运行时循环，但未来若 `data/` 引入 `db/` 辅助类型将立即形成环。
- **建议修复**：将纯契约数据类 `WarehouseConnectionConfig` 下沉至 `src/datapilot/core/`（或由 `db/datasources.py` 返回 `core` 契约/字典，由调用层组装适配器配置），并在 [tests/unit/test_architecture_boundaries.py](../tests/unit/test_architecture_boundaries.py) 增加禁止 `db/` 导入 `data/` 的边界测试。
- **验收标准**：`db/` 仅依赖 `core/` 与基础设施库，架构边界单测全绿。

### [ ] P2-3：可观测链路与存储清理的 3 处收口缺口
- **影响**：
  1. **Trace Spans 未自动落库**：[src/datapilot/agent/orchestrator.py](../src/datapilot/agent/orchestrator.py#L318) 写死 `spans_json=[]`，`PostgresSpanExporter.flush_to_store()`（[tracing.py](../src/datapilot/observability/tracing.py#L211-L283)）未被 `AgentOrchestrator` 自动调用；
  2. **SQL 审计日志解耦过松**：`DataExecutor` 不直接写 `sql_audit_logs`（依赖上层显式落账），且 `sql_audit_logs` 缺 `roles`/`dept_id` 与专属 PII 拦截字段，`audit_traces` 缺费用估算列；
  3. **TTL 清理未删磁盘文件**：[LineageManager.purge_expired()](../src/datapilot/memory/lineage.py#L260-L282) 仅删除 PG `data_objects` 元数据行，未联动调用 `ParquetStore.cleanup_expired()` 删除过期 Parquet 文件，长期运行会堆积本地磁盘。
- **建议修复**：在 `AgentOrchestrator` 结束路径接入 `PostgresSpanExporter` 快照落盘；提供统一的 `DataObject` 过期清理协调函数（同时清理磁盘 Parquet 与 PG 元数据行，并仅删已过期无活跃引用的文件）。
- **验收标准**：单测验证单次运行后 `audit_traces.spans_json` 非空；过期清理单测验证 PG 行与磁盘 `.parquet` 同步回收。

### [ ] P2-4：前端图表渲染器尚未消费 `ChartSpec.template_config`
- **影响**：[web/src/lib/types.ts](../web/src/lib/types.ts#L52) 定义了 `template_id` 与 `template_config`，但 [web/src/lib/echarts-builder.ts](../web/src/lib/echarts-builder.ts) 与 [ChartCard.tsx](../web/src/components/ChartCard.tsx) 尚未读取 `template_config` 参与 ECharts 选项组装，导致 `skills/charts/*.json` 中的配色/格式/样式配置暂未在前端生效。
- **建议修复**：在 `echarts-builder.ts` 中增加安全的白名单映射层（只消费经后端校验的纯数据样式字段，严禁执行函数字符串），并在 `echarts-builder.test.ts` 补单测。
- **验收标准**：携带 `dual_axis_spend_rate` 等 `template_config` 的 `ChartSpec` 渲染出的 ECharts option 体现模板配置。

### [ ] P2-5：其他安全与健壮性小补强（可打包清理）
- **`_UNSAFE_SCRIPT_RE` 扩展**：[src/datapilot/core/contracts.py](../src/datapilot/core/contracts.py#L22-L24) 目前拦截 `function(`、`=>`、`javascript:`、`<script`、`\bon[a-z]+=`，建议补充 `<img`、`<svg`、`<iframe`、`vbscript:`、`eval(`，进一步纵深防 XSS。
- **多数据源同名表权限键**：[UserContext.table_grants](../src/datapilot/core/security.py#L141) 当前仅以 `table_fqn` 为键，若未来同时挂载两套不同数据源且存在同名 `db.table` 会无法独立授权，建议在扩展多源治理时评估升级为 `(datasource_id, table_fqn)` 或强制带库/源前缀。
- **Checkpointer 连接池超时**：[src/datapilot/db/checkpointer.py](../src/datapilot/db/checkpointer.py#L204-L214) 独立开的 `psycopg_pool.AsyncConnectionPool` 未设置 `statement_timeout`（主库引擎 [db/engine.py](../src/datapilot/db/engine.py#L25-L26) 已设），建议对齐补上防止异常长查询挂死连接。
- **注册接口前后端校验对齐**：[web/src/app/register/page.tsx](../web/src/app/register/page.tsx#L36-L39) 必填 `requested_dept`/`apply_reason`，而后端 [routes_auth.py](../src/datapilot/api/routes_auth.py#L42-L43) 允许为空字符串（若 `platform-governance-console` 即将落地简化注册流程，可直接按新提案统一去除）。
- **未提交依赖确认**：工作区 [pyproject.toml](../pyproject.toml#L28) 新增了 `socksio>=1.0.0`（用于 SOCKS 代理访问云端模型 API），提交前确认是否正式留用并保留同步的 `uv.lock`。
- **后置门禁补全（低优）**：[src/datapilot/data/post_gates.py](../src/datapilot/data/post_gates.py) 尚未实现列级统计摘要与比率区间/除零/数量级异常提示，0 行探针暂只覆盖顶层单表 `SELECT`。

---

## 附录：OpenSpec 自身小卫生项

- [ ] [openspec/specs/python-project-baseline/spec.md](../openspec/specs/python-project-baseline/spec.md#L9-L19) 仍描述旧的 `[tool.uv] package = false` 无包基线，与当前 `hatchling` `src/datapilot` 包形态不符，后续可同步更新。
- [ ] 新归档的 3 份 Layer 7 规格（`auth-and-rbac`、`workbench-api-and-streaming`、`web-analysis-workbench`）的 `## Purpose` 节均保留了归档工具自动生成的 `TBD - created by archiving change api-and-web-workbench. Update after archive.` 占位符，可补写简明目的说明。
