# DataPilot 项目结构框架与技术选型规范

> **文档定位**：承接 [06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md)（七层整体架构）与 [07-datapilot-architecture-decisions.md](./07-datapilot-architecture-decisions.md)（ADR-01 ~ ADR-10），定义仓库宏观分层框架、模块依赖边界与各层核心技术选型（2026-12-20 按 MVP Steps 1–4 实装校准）。  
> **演进原则**：本文只锁定**顶层目录职责、核心模块边界与技术选型基线**，不预先固化具体文件名；进入编码后各模块内部文件按实际复杂度自然拆分演进。

---

## 一、仓库宏观框架（Monorepo）

紧贴当前仓库根目录下已搭建的 `Python 3.12 + uv + ruff + mypy + pytest + Docker CI/CD` 基线，采用**单仓 Monorepo** 组织前后端、技能配置、沙箱镜像与评测资产，确保 `ChartSpec` 等跨端协议变更可在一个 PR 内原子同步。

```text
DataPilot/
├── pyproject.toml / uv.lock / alembic.ini  # Python 3.12 hatchling src 包、锁文件与 Alembic 迁移配置
├── Dockerfile                              # 后端运行时镜像（当前为基线镜像，待切换 uvicorn 与打包 skills/）
├── deploy/                                 # 本地 PG 17 编排与 deploy/test-warehouse/（独立 MySQL 8.2 + Doris 3.0 测试数仓）
├── docs/                                   # 调研、整体架构设计、ADR、选型规范、MVP 问答与缺口清单
├── scripts/                                # 本地冒烟、演示初始化与评测脚本
├── src/datapilot/                          # 【后端核心工程】Python 3.12 模块化主服务
├── web/                                    # 【前端工程】Next.js 15 自适应分屏工作台 + 5 面板管理台（REST/SSE/ChartSpec 解耦）
├── evals/                                  # 【评估资产】dev_tuning 与 heldout_golden 隔离评测集
└── tests/                                  # 离线单元测试（tests/unit/，CI 必跑）与实库集成测试（tests/integration/）
```

---

## 二、后端核心模块边界与依赖方向（`src/datapilot/`）

后端采用**六边形 / 分层模块化结构**，核心目标是让 `agent/` 保持极简且 100% 业务无关，让引擎差异收敛在 `data/adapters/` 内：

| 一级模块包 | 对应架构层 | 核心职责（宏观边界） |
| :--- | :---: | :--- |
| `core/` | 全局内核契约 | 零业务与框架反转依赖的共享契约（`DataObjectMeta`、`ChartSpec` **7 类图表**与资格矩阵、`HarnessPolicy` 三道刹车、`UserContext`、`MultiFernet`、三档异常），仅白名单依赖 `pydantic`/`pydantic-settings`/`cryptography` |
| `agent/` | Layer 3 | 极简业务无关 **2 节点（`model ⇄ tools`）ReAct 循环内核**（LangGraph + 3 道硬刹车 + 0-Token 数字溯源钩子）、`PromptComposer` 历史预算截断与固定 **4 个原子 Tools**（`retrieve_context` / `run_warehouse_sql` / `run_duckdb_sql` / `render_report_block`） |
| `semantic/` | Layer 1 | 本体/多路径指标 `routes[]`/三态可加性/通用业务规则、PG 混合检索（单表 `semantic_embeddings` 分桶同 ID RRF + `pg_trgm` + `value_anchors` + 无 Embed 目录兜底）、DDL 轻量起草、`commit_draft_bundle()` 原子漂移标脏与 YAML `SemanticBundle` 导入导出 |
| `data/` | Layer 2 | **零 `db/` 依赖的无状态执行层**：90% 通用 `sqlglot[c]` AST 硬护栏（只读、显式投影子查询 RLS、顶层分区、三态与 1:1 主键感知扇出）、10% 只读 `WarehouseAdapter`（Doris / MySQL）、本地不可变 Zstd Parquet、瞬时 `:memory:` DuckDB（Arrow 零拷贝注册）与后置门禁（40 行预览/PII 掩码/0-Token 溯源） |
| `memory/` | Layer 3 | 极简 `DataObject` 血缘记录（`record_object` / `get_object` / `list_session_objects`） |
| `llm/` | 模型网关层 | 统一 OpenAI 兼容客户端与四角色路由（`Reasoning` / `Fast` / `Embed` / `Judge`，单默认兜底 + `Embed` 严格显式开启 + `tenacity` 重试 + `tiktoken` 真 Token 计数 + PG 模型配置池热切） |
| `observability/` | Layer 4 | 标准 OpenTelemetry (`opentelemetry-api/sdk`) `setup_telemetry()` + `PostgresSpanExporter`（已接上线写入 `audit_traces.spans_json`）+ PG 1:N 审计仓库（`audit_traces` / `sql_audit_logs`）+ `structlog` |
| `db/` | 基础设施层 | PostgreSQL 17 连接池（`psycopg3` + SQLAlchemy 2.0 Core 单一事实源 **22 表**定义）、Alembic 迁移（`0001`–`0005`）、加密数据源与模型配置仓储 |
| `api/` | Layer 7 接入 | FastAPI REST + SSE 路由（管理员开户、Cookie/CSRF、RBAC/用户 RLS、纯 PG 分域仓储 `auth_store.py` / `rbac_store.py` / `chat_store.py` + 薄门面 `store.py`、5 面板 `/admin` 管理台、`410 OBJECT_EXPIRED` 过期提示） |

### 模块间依赖铁律

```mermaid
flowchart LR
    API["api/ (REST · SSE · Auth/RBAC · 3域Store)"] --> AGENT["agent/ (2节点内核 · 3刹车 · 4工具 · 溯源)"]
    API --> SEM["semantic/ (目录 · 检索 · 漂移联动)"]
    API --> DATA["data/ (AST护栏 · Adapter · Parquet · DuckDB)"]
    API --> MEM["memory/ (DataObject血缘)"]
    API --> LLM["llm/ (四角色模型网关)"]
    API --> OBS["observability/ (OTel · PG 审计)"]
    API --> DB["db/ (PG 17 · 22表 · 0001~0005)"]
    AGENT --> SEM & DATA & MEM & LLM & OBS
    SEM --> DATA & DB
    MEM --> DB
    OBS --> DB
    API & AGENT & SEM & DATA & MEM & LLM & OBS & DB --> CORE["core/ (通用契约与安全基座)"]
```

> **现状说明**：`data/` 实际做到仅依赖 `core/`（零 `db`/`observability` 依赖，极易离线单测）；唯一待收口的小倒挂是 `db/datasources.py` 导入了 `data.adapters.base.WarehouseConnectionConfig`（已登记在 [11-datapilot-architecture-audit-and-fix-backlog.md](./11-datapilot-architecture-audit-and-fix-backlog.md) 待下沉至 `core/`）。

代码演进中必须通过 Code Review 与 [test_architecture_boundaries.py](../tests/unit/test_architecture_boundaries.py) 守住三条硬边界：
1. **`core/` 零业务与框架反转依赖**：不依赖 FastAPI、SQLAlchemy、LangGraph、数仓驱动或具体业务域逻辑（仅白名单允许 `pydantic` / `pydantic_settings` / `cryptography`）。
2. **`agent/` 零数仓、数据库与传输协议耦合**：禁止直接 `import` Doris/MySQL 驱动、`db/` 持久化层或 FastAPI HTTP 对象，全部经 `tools/` 与依赖注入协议调用。
3. **通用护栏零引擎分支**：`data/guardrails/` 禁止出现 `== "doris"` / `== "mysql"` 等引擎特判（由 AST 边界测试强制拦截），引擎差异一律封装进 `WarehouseAdapter` 接口。

---

## 三、逐层技术选型规范与避坑说明

### 3.1 后端与数据工程栈（Python 3.12）

| 能力域 | 选定技术栈 | 选型理由与关键避坑说明 |
| :--- | :--- | :--- |
| **Web 与数据契约** | `FastAPI` + `Uvicorn` + `Pydantic v2` + `pydantic-settings` + `sse-starlette` + `pyyaml`（已锁定） | Pydantic v2 统一 API、Tool Schema、`ChartSpec` 与语义配置契约；`pyyaml` 支撑 `SemanticBundle` 与 Skill frontmatter；SSE 支撑步骤流与 HITL 恢复 |
| **Agent 核心编排** | `langgraph`（已锁定，**已移除 `langgraph-checkpoint-postgres`**，禁引入重型 `langchain` 封装） | 只使用极简 `model ⇄ tools` 两节点状态图；对话历史直接从 PG `chat_turns` 加载 |
| **LLM 网关与 Token** | `openai`（`AsyncOpenAI`）+ 自研薄 `LlmRouter` + `tenacity` + `tiktoken`（已锁定） | 统一 OpenAI 兼容协议按 4 角色单默认+显式 `Embed` 路由，支持 PG 模型配置池热切；用真实 Tokenizer 裁剪历史 |
| **系统单库底座** | **PostgreSQL 17**（`pgvector/pgvector:pg17`）+ **`SQLAlchemy 2.0 Core`** + **`psycopg[binary,pool]` (psycopg3)** + `alembic` + `pgvector`（已锁定） | **弃用 ORM 改用 Core**，杜绝异步懒加载连接泄漏；当前 **22 张表**（`0001`–`0005`），单表 `semantic_embeddings` 不定维 `HALFVEC()` + `pg_trgm` |
| **SQL AST 护栏** | **`sqlglot[c]`**（已锁定） | C 加速（mypyc）解析与改写，原生支持 `doris` / `mysql` / `duckdb` 等方言，一份代码通吃 90% 通用护栏（只读、显式投影子查询 RLS、分区裁剪、三态与 1:1 主键感知扇出） |
| **数仓只读连接器** | **`PyMySQL`**（已锁定；当前每次查询经 `asyncio.to_thread` 独立建连并在 `finally` 释放，受控连接池规划于 Phase 2） | Apache Doris 100% 兼容 MySQL 协议，`PyMySQL` 对 Doris 协议细节实战兼容性最稳；大结果集场景后续可按需扩展 Doris Arrow Flight |
| **状态外置与二次计算** | **`pyarrow` + `duckdb`**（已锁定） | PyArrow 原子写入不可变 Zstd Parquet（MVP 存本地目录，多机共享盘/PG 规划于 Phase 2，**零新增 MinIO**）；Python 侧校验读入 Arrow Table 后交由全程 `enable_external_access=false` 的瞬时 `:memory:` DuckDB 零拷贝 `conn.register()` 查询 |
| **按需代码隔离沙箱** | **`docker` Python SDK**（或 K8s API）管理无网容器池（**Phase 2 规划，尚未入 `pyproject.toml`**） | 主后端镜像保持极轻；90% 查询不启动沙箱，仅复杂统计由 AI 按需触发 `--network=none --read-only` 隔离容器，强限 CPU/内存/超时 |
| **可观测与合规审计** | **`opentelemetry-api/sdk`** + 薄 `PostgresSpanExporter` + **`structlog`**（已锁定）；`opentelemetry-exporter-otlp` + `prometheus-client`（**Phase 2 规划**） | 面向标准 OpenTelemetry 接口编程，默认复用已有 PG 1:N 审计表（`audit_traces`/`sql_audit_logs`），**零新增 ClickHouse/Redis**；后续加挂 OTLP Exporter 即可零代码切接 Langfuse / Jaeger / Tempo |
| **认证、凭据与 MCP** | stdlib `hashlib.scrypt` + PG 不透明 `dp_session` Cookie + 双锁 CSRF + **`cryptography` (`MultiFernet`)**（已锁定）；`authlib`（企业 SSO/OAuth2）+ `fastmcp`（**Phase 2 规划**） | 不透明 Cookie 实时回查角色/封禁状态（规避 JWT 撤销滞后）；数仓只读密码统一 `MultiFernet` 加密落库支持多密钥轮换；`AuthProvider` 协议预留对接企业 SSO |

### 3.2 前端交互工作台栈（`web/`，已实装精简栈）

> 前后端通过 `REST + SSE + 纯数据 ChartSpec JSON` 严格解耦（经 Next.js 同源流式代理 `/api/[...path]` 转发 Cookie 与 SSE）。MVP 有意保持极简依赖，未引入 `shadcn/ui`、`@tanstack/react-table`、`Zustand` 与 `TanStack Query`。

| 能力域 | 实际锁定技术栈（`web/package.json`） | 核心作用 |
| :--- | :--- | :--- |
| **应用框架** | `Next.js 15`（App Router）+ `React 19` + `TypeScript 5.8` + `pnpm` | 承载自适应分屏工作台（`/`）、登录页（`/login`）、5 面板 `/admin` 管理台（含 Trace `spans_json` 展开与漂移提示）及同源流式代理（`/api/[...path]`） |
| **样式与内容渲染** | `Tailwind CSS v4` + `lucide-react` + `react-markdown` + `remark-gfm` | 定制化 CSS Token 与自适应分屏组件，安全渲染 Markdown 报告 |
| **交互式图表引擎** | **`Apache ECharts 5.6`** | 覆盖 **7 类 `ChartType`**（`line`/`bar`/`stacked_bar`/`pie`/`dual_axis`/`kpi_card`/`table`）、`tooltip.renderMode="richText"` 零 JS 防 XSS、基于后端 `eligible_chart_types` 的 0ms 本地图表切换 |
| **数据表、状态与测试** | 原生 React Hooks + `fetch` SSE 客户端 + 轻量受控表格（搜索/排序/20 行分页）+ **`Vitest` + `@testing-library/react`** | 零重型状态管理与表格库开销，对象过期（HTTP `410 OBJECT_EXPIRED`）温和提示用户重新提问 |

### 3.3 研发工程与质量基线

- **依赖与构建**：后端 `uv`（严格 `--locked` 锁文件）+ 多阶段 `python:3.12-slim` `Dockerfile`（待升级为 `uvicorn` 启动并内置 `skills/`）；前端 `pnpm`（`pnpm-lock.yaml`，`web/Dockerfile` 待补充）。
- **静态检查与测试**：后端 `ruff`（lint + format）、`mypy`（`disallow_untyped_defs = true`）、`pytest` + `pytest-asyncio` + `pytest-cov`（CI 离线跑 `-m "not eval and not integration"`）；前端本地已备 `pnpm lint` / `pnpm typecheck` / `pnpm test` / `pnpm build`（接入云端 CI 门禁见 [11-datapilot-architecture-audit-and-fix-backlog.md](./11-datapilot-architecture-audit-and-fix-backlog.md)）。
- **安全与发布门禁**：`gitleaks` 密钥扫描、`actionlint`、`docker-check` 与 `cd.yml`（SBOM + Attestation）均已在 `.github/workflows/` 生效。

---

## 四、演进与落地约定

1. **标准 `src` 包形态已激活**：[pyproject.toml](../pyproject.toml) 已采用 `hatchling` 标准 `src/datapilot` 包布局，`mypy` 扫描 `["src", "tests"]`，覆盖率统计聚焦 `["src/datapilot"]`。
2. **结构随迭代微调**：模块内具体文件按单一职责随功能演进拆分，但上述**顶层分区、模块依赖铁律与核心选型边界**作为工程基线长期保持稳定，重大调整通过更新 ADR 记录留档。
3. **主链路收缩说明（2026-12-20）**：已移除 `skills/`、`sandbox/`、`evolution/`、`preferences`、`Self-Judge`、HITL 大纲确认、部门两级治理、`/setup`、`/register`、冻结报告快照与 SQL 缓存门禁，聚焦稳定可观测的「权限校验 → 语义检索 → AST 护栏取数 → DuckDB 计算 → 7 类图表 → 0-Token 数字溯源 → OTel Trace 落库」主链路；上述裁剪项如未来出现明确业务诉求再按需增补。
