# DataPilot 项目结构框架与技术选型规范

> **文档定位**：承接 [06-datapilot-architecture-design.md](./06-datapilot-architecture-design.md)（七层整体架构），定义仓库宏观分层框架、模块依赖边界与各层核心技术选型。  
> **演进原则**：本文只锁定**顶层目录职责、核心模块边界与技术选型基线**，不预先固化具体文件名；进入编码后各模块内部文件按实际复杂度自然拆分演进。

---

## 一、仓库宏观框架（Monorepo）

紧贴当前仓库根目录下已搭建的 `Python 3.12 + uv + ruff + mypy + pytest + Docker CI/CD` 基线，采用**单仓 Monorepo** 组织前后端、技能配置、沙箱镜像与评测资产，确保 `ChartSpec` 等跨端协议变更可在一个 PR 内原子同步。

```text
DataPilot/
├── pyproject.toml / uv.lock / Dockerfile   # Python 后端依赖锁、质量门禁与运行时镜像
├── deploy/                                 # 本地与单机部署编排（PG 17、Prometheus 等）
├── docs/                                   # 调研、整体架构设计与选型规范
├── skills/                                 # 【出厂内置技能库】只读内置模板（图表 + 分析 SOP），启动自动扫描；支持与 PG 后台上传版热叠加
│   ├── charts/                             # 专业分析图表模板（适用说明 + 纯数据 JSON 映射，零 JS 防 XSS）
│   └── analysis/                           # 通用分析方法论 SOP（不硬编码物理表名）
├── sandbox/                                # 【按需隔离沙箱镜像】与主后端物理分离的无网科学计算容器定义
├── src/datapilot/                          # 【后端核心工程】Python 3.12 模块化主服务
├── web/                                    # 【前端工程】双栏主工作台 + 治理后台（REST/SSE/ChartSpec 解耦）
├── evals/                                  # 【评估资产】dev_tuning 与 heldout_golden 隔离评测集与对比账本
└── tests/                                  # 离线单元测试（CI 必跑）与实库集成测试
```

---

## 二、后端核心模块边界与依赖方向（`src/datapilot/`）

后端采用**六边形 / 分层模块化结构**，核心目标是让 `agent/` 保持极简且 100% 业务无关，让引擎差异收敛在 `data/adapters/` 内：

| 一级模块包 | 对应架构层 | 核心职责（宏观边界） |
| :--- | :---: | :--- |
| `core/` | 全局内核契约 | 零外部依赖的共享数据结构（`DataObjectMeta`、`ChartSpec`、`HarnessPolicy`、`UserContext`）、统一异常与鉴权安全基座 |
| `agent/` | Layer 3 | 极简业务无关 ReAct 异步循环内核（透明 PG 状态表 + 悬挂终态归一 + 5 类硬刹车，不引入 LangGraph）、`Fast/Deep` 策略包、动态提示词与两级上下文预算、3 类按需隔离专用子体（`Self-Judge` / `Explore` / `Parallel Worker`）及固定 7~8 个通用原子 Tools |
| `semantic/` | Layer 1 | 本体/多路径指标 `routes[]`/三态可加性/通用业务规则模型、自适应混合检索（`pgvector` + 进程内 `BM25` + 极简编码字典）、模块级版本发布包、轻量起草（读数仓主键与水位线）、结构漂移监测、业务事件只读采集旁路 |
| `data/` | Layer 2 | 90% 通用 `sqlglot` AST 硬护栏（只读、子查询包裹 RLS、顶层分区、三态与扇出、后置 0-Token 数字溯源）、10% 可插拔只读 `WarehouseAdapter`（Doris / MySQL）、不可变 Zstd Parquet 存储、无状态瞬时 `:memory:` DuckDB 及按需无网容器沙箱调度 |
| `memory/` | Layer 3 | `DataObject` 血缘图与局部重算判定、显式确认制个人/部门长期偏好（冲突覆盖 + 休眠 + 界面开关） |
| `llm/` | 模型网关层 | 统一 OpenAI 兼容客户端与四角色解耦路由（`Reasoning` / `Fast` / `Embed` / `Judge`，支持云端 API 与内网 vLLM 热切） |
| `observability/` | Layer 4 | 面向标准 OpenTelemetry (OTel) 接口的链路/指标埋点（默认落已有 PG Trace 与合规审计表 + Prometheus，可零代码插拔 Langfuse） |
| `evolution/` | Layer 6 | 离线摩擦信号聚类、4 类候选提案审批流、联动回归验证与版本发布回滚 |
| `db/` | 基础设施层 | PostgreSQL 17 连接池（`psycopg3` + SQLAlchemy Core 单一事实源表定义）与 Alembic 数据库迁移 |
| `api/` | Layer 7 接入 | FastAPI REST + SSE 路由（工作台/治理台/数据源配置）、IM 办公入口适配、无状态只读 FastMCP 服务 |

### 模块间依赖铁律

```mermaid
flowchart LR
    API["api/ (REST · SSE · IM · MCP)"] --> AGENT["agent/ (极简内核 · 策略 · 工具 · 子体)"]
    API --> SEM["semantic/ (治理与检索)"]
    API --> EVO["evolution/ (提案与发布)"]
    AGENT --> SEM
    AGENT --> DATA["data/ (AST护栏 · Adapter · Parquet · DuckDB · 沙箱)"]
    AGENT --> MEM["memory/ (血缘与偏好)"]
    AGENT --> LLM["llm/ (四角色模型网关)"]
    SEM & DATA & MEM & EVO --> DB["db/ (PostgreSQL 17 单库多用)"]
    API & AGENT & SEM & DATA --> OBS["observability/ (标准 OTel 接口)"]
    API & AGENT & SEM & DATA & MEM & LLM & EVO --> CORE["core/ (零依赖通用契约)"]
```

代码演进中必须通过 Code Review 与依赖检查守住三条硬边界：
1. **`core/` 零业务与框架反转依赖**：不依赖 FastAPI、数仓驱动或具体业务域逻辑。
2. **`agent/` 零数仓与传输协议耦合**：禁止直接 `import` Doris/MySQL 驱动、DB 或 FastAPI HTTP 对象，全部经 `tools/` 与协议接口调用；`agent/` 仅接收外部注入的抽象 Checkpointer，PG `AsyncPostgresSaver` 装配统一留在 `api/` 启动层。
3. **通用护栏零引擎分支**：AST 护栏模块禁止出现 `if engine == "doris"` 特判，引擎差异（如 `EXPLAIN` 格式与超时参数）一律封装进 `WarehouseAdapter` 接口。
4. **仓储与异常分层约定**：各业务域的持久化仓储（如 `semantic/store.py`、未来的 `memory/store.py` / `evolution/store.py`）放在各自业务包内单向调用 `db/`，避免 `db/` 反向耦合业务模型；跨模块通用基类异常（`DataPilotError`、`NotFoundError`）放 `core/errors.py`，业务专属异常（如 `PublishError`）留在对应业务包 `errors.py`。

---

## 三、逐层技术选型规范与避坑说明

### 3.1 后端与数据工程栈（Python 3.12）

| 能力域 | 选定技术栈 | 选型理由与关键避坑说明 |
| :--- | :--- | :--- |
| **Web 与数据契约** | `FastAPI` + `Uvicorn` + `Pydantic v2` + `pydantic-settings` + `sse-starlette` | Pydantic v2 统一 API、Tool Schema、`ChartSpec` 与语义配置契约，与仓库严格 `mypy` 无缝配合；SSE 原生支持步骤流与报告块流式推送 |
| **Agent 核心编排** | **极简自研异步循环 + 透明 PG 会话/步骤表（不引入 LangGraph）** | 已定稿（详见 [12-agent-layer-design-and-qa.md](./12-agent-layer-design-and-qa.md)）：核心循环仅 200~300 行，规避框架私有存档与业务表双写撕裂、黑盒排错及升级负担，等价支持长时暂停恢复（`waiting_user`）与 `interrupted` 归一 |
| **LLM 网关与 Token** | `openai`（`AsyncOpenAI`）+ 自研薄 `ModelRouter` + `tenacity` | 统一 OpenAI 兼容协议按角色热切云端 API 与内网 vLLM（未配 `FAST`/`JUDGE` 自动回落主模型）；**优先读接口实测 `usage.prompt_tokens` + 保守经验系数兜底（不引入 `tiktoken`）**，兼容多厂商模型且零离线词表依赖；未来需多项目配额时可无缝外置 `LiteLLM Proxy` |
| **系统单库底座** | **PostgreSQL 17**（`pgvector/pgvector:pg17`）+ **`SQLAlchemy 2.0 Core`** + **`psycopg[binary,pool]` (psycopg3)** + `alembic` | **关键一致点**：`langgraph-checkpoint-postgres` 原生基于 `psycopg3`，全栈统一 `psycopg3` 避免与 `asyncpg` 混用两套连接池；**弃用 ORM 改用 Core**，杜绝异步懒加载连接泄漏；`pgvector halfvec` 配合进程内轻量中英文 `BM25` 支撑混合检索（零 `pg_trgm` 扩展） |
| **SQL AST 护栏** | **`sqlglot[c]`** | C 加速（mypyc）解析与改写，原生支持 `doris` / `mysql` / `duckdb` 等 30+ 方言，一份代码通吃 90% 通用护栏（只读、子查询包裹 RLS、分区裁剪、扇出检测） |
| **数仓只读连接器** | **`PyMySQL`**（封装于受控线程池 + 连接池） | Apache Doris 100% 兼容 MySQL 协议，`PyMySQL` 对 Doris 协议细节实战兼容性最稳；大结果集场景后续可按需扩展 Doris Arrow Flight |
| **状态外置与二次计算** | **`pyarrow` + `duckdb`** | PyArrow 写入不可变 Zstd Parquet（单机存本地挂载目录，多机存已有 PG 或公司共享盘，**零新增 MinIO**）；`duckdb` 现拉现毁 `:memory:` 实例零拷贝查询 Parquet，兼顾多 Worker 断点续传与零 OOM |
| **按需代码隔离沙箱** | **`docker` Python SDK**（或 K8s API）管理无网容器池（生产可选 `gVisor runsc`）；独立镜像预装 `pyarrow/pandas/numpy/scipy/statsmodels/scikit-learn` | 主后端镜像保持极轻；90% 查询不启动沙箱，仅复杂统计由 AI 按需触发 `--network=none --read-only` 隔离容器，强限 CPU/内存/超时 *(Phase 1 先靠 Doris/MySQL + DuckDB 覆盖，不提前建容器池，待出现真实 Python 统计建模需求再立项补上)* |
| **可观测与合规审计** | **`opentelemetry-api/sdk`** + `opentelemetry-exporter-otlp` + 薄 `PostgresSpanExporter` + **`prometheus-client`** + **`structlog`** | 面向标准 OpenTelemetry 接口编程，默认复用已有 PG（Trace + 审计表）与 Prometheus，**零新增 ClickHouse/Redis**；后续改配置即可零代码切接 Langfuse / Jaeger / Tempo *(Phase 1 先用 `structlog` + 1 张 PG 问数审计表起步，流量上来后再叠加完整 OTel 导出器与 Prometheus)* |
| **认证、凭据与 MCP** | `authlib`（企业 SSO/OAuth2）+ PG 不透明 Session 令牌 + **`cryptography`**（AES-GCM/Fernet）+ **`fastmcp`** | 不透明令牌实时回查角色/封禁状态（规避 JWT 撤销滞后）；DBA 分配的数仓只读密码必须加密落库严禁明文；`fastmcp` 无状态透传只读能力 |

### 3.2 前端交互工作台栈（`web/`）

> 前后端通过 `REST + SSE + 纯数据 ChartSpec JSON` 严格解耦；以下为默认推荐栈，如团队更熟悉 Vue 3 生态可零架构成本替换为 `Vue 3 / Nuxt + Naive UI + Apache ECharts`。

| 能力域 | 推荐技术栈 | 核心作用 |
| :--- | :--- | :--- |
| **应用框架** | `Vite` + `React` + `React Router` + `TypeScript` + `pnpm` | 轻量纯前端 SPA（无服务端渲染复杂度、开发热更新与 CI 构建极快），覆盖 6 页治理后台与后续双栏交互工作台，全链路 TypeScript 类型安全 |
| **样式与基础组件** | `Tailwind CSS` + `shadcn/ui` | 干净的企业级数据产品质感，无重度组件库黑盒约束，易定制双栏报告画布与溯源高亮 |
| **交互式图表引擎** | **`Apache ECharts`** | 原生支持双轴、热力图、漏斗、瀑布、散点、主题与 PNG/SVG 导出；前端安全渲染器接收纯数据 `ChartSpec` + 图表资格矩阵，实现 0ms 秒切与零 XSS 风险 |
| **大数据表格与状态** | `@tanstack/react-table` + `Zustand` + `TanStack Query` | 撑住万行级结果分页/排序/CSV 导出；Zustand 驱动报告画布与 0ms 本地图表切换；TanStack Query 管理治理台 CRUD 缓存 |

### 3.3 研发工程与质量基线（延续已有配置）

- **依赖与构建**：后端 `uv`（严格 `--locked` 锁文件）+ 多阶段 `python:3.12-slim` Docker 镜像；前端 `pnpm` + 独立 `web/Dockerfile`。
- **静态检查与测试**：`ruff`（lint + format）、`mypy`（`disallow_untyped_defs = true`）、`pytest` + `pytest-asyncio` + `pytest-cov`（CI 离线跑 `-m "not eval and not integration"`；黄金回归跑 `-m eval`）。
- **安全门禁**：`gitleaks` 密钥扫描与 `actionlint`（已在 `.github/workflows/ci.yml` 生效）。

---

## 四、演进与落地约定

1. **包布局与渐进演进**：仓库已采用标准 `src/datapilot` 包布局；上述 10 个一级子包为远期演进地图，Phase 1 聚焦核心主干（`semantic/`、`data/`、`agent/`、`api/` 及薄 `db/`、`core/`），未到真实需求前不为凑目录写空壳；`db/tables.py` 后期超过约 10 张表时可在 `db/tables/` 下按域拆分，保持单向依赖与红区门禁不变。
2. **结构随迭代微调**：模块内具体文件按单一职责随功能演进拆分，但上述**顶层分区、模块依赖铁律与核心选型边界**作为工程基线长期保持稳定，重大调整通过新增 ADR 记录留档。
3. **Skill 双层加载与热维护机制**：
   - **内置层（只读兜底）**：系统启动时自动扫描仓库 `skills/` 目录，加载出厂专业图表模板与分析 SOP，保证开箱即用；
   - **动态层（免发版热更新）**：支持在 Web 后台上传 Skill 包或在线新建/编辑/启停，经格式校验后存入已有 **PostgreSQL `skills` 表**（按个人私有 / 部门共享 / 企业管理员审核发布分级）；
   - **统一读取优先级**：运行时 `SkillRegistry` 对 Agent 透明屏蔽来源差异，按 **`个人/部门自定义（PG） > 企业后台发布（PG） > 出厂内置目录（skills/）`** 叠加覆盖（删除自定义即无损回退内置版）；
   - **安全底线**：后台上传/编辑的 Skill 严格限定为纯文本 Markdown 与经 Pydantic 校验的纯数据 JSON，严禁携带可执行 JS 或 Python 脚本。
