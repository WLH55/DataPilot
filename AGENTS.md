# AGENTS.md

本文件是 **DataPilot** 仓库的最高优先级协作与工程规范，所有 AI Agent 与开发者在分析、设计、编码与评审时必须严格遵守。

---

## 1. 沟通与表达规范

- **语言**：面向用户的叙述默认使用简体中文；代码、命令和技术标识保持英文。
- **结构**：先给**影响与结论**，再给**行动、待决策和必要证据**；没有对应内容就省略。
- **降噪**：技术细节只保留对理解结论、判断风险或复现结果有帮助的部分。
- **通俗易懂**：始终使用中文交流，少用专业术语和黑话；如必须使用，必须同步用大白话和具体例子向用户讲清楚。

---

## 2. 核心工程原则

1. **不要假设，不要隐藏困惑，主动暴露权衡取舍**：需求有歧义、存在架构冲突或发现规范与 CI 门禁打架时，先向用户明确指出并给出推荐方案，绝不闷头猜测。
2. **只写解决当前问题的最小代码，不做任何推测性功能**：不为“将来可能会用到”的场景提前造轮子、加开关或预留空壳。
3. **只修改必须改的地方，只清理自己产生的问题**：禁止顺手重构无关代码、改动无关格式或触碰任务外的文件。
4. **明确定义成功标准，验证通过前持续迭代**：每次改动前先对齐验收条件，必须通过本地静态检查与测试验证才算完成。

### 反过度工程 / 反防御性编程

- **反过度工程**：不引入架构文档明确否决的重型组件（如 Neo4j、Milvus、MinIO、ClickHouse、8B Reranker、重型 `langchain` 封装）；业务细节（如归因延迟天数、时区、币种禁忌）一律配置在语义层，严禁在内核代码里为单个业务坑写死特化字段或 `if/else`。
- **反防御性编程**：只在**系统外部边界**做严格校验与显式报错（用户输入、LLM 输出、外部数仓/HTTP 响应、权限鉴权、上传 Skill）；在已经由 Pydantic v2 / 强类型注解约束好的内部调用链路里，禁止堆砌无意义的空值兜底、重复参数检查或宽泛 `try/except Exception` 静默吞异常。

### 代码密度与抽取标准

- **本仓库代码由人类逐行审查，改动体积直接决定审查负担，控制体积是硬要求。**
- 保持高信噪比与紧凑逻辑：不为只使用一次的 3~5 行代码拆出碎片函数或额外文件；只有当逻辑在多处真正复用（≥ 2~3 处）或存在明确独立职责边界时才抽取抽象。

---

## 3. 项目定位与权威文档

DataPilot 是面向企业级只读数仓（**Apache Doris + MySQL**）的智能问数与分析报告 Data Agent（聚焦 Google 投放广告、App 会员订阅与常规互联网产品分析；不负责数仓 ETL 开发）。

涉及架构边界、模块职责或技术选型时，必须先查阅以下单一事实源文档（不凭空猜测）：
- 整体七层架构：[docs/06-datapilot-architecture-design.md](docs/06-datapilot-architecture-design.md)
- 核心架构决策（ADR-01 ~ ADR-10）：[docs/07-datapilot-architecture-decisions.md](docs/07-datapilot-architecture-decisions.md)
- 项目结构框架与技术选型：[docs/08-datapilot-project-structure-and-tech-stack.md](docs/08-datapilot-project-structure-and-tech-stack.md)
- 自动化测试与分级审查体系：[docs/09-datapilot-testing-and-review-strategy.md](docs/09-datapilot-testing-and-review-strategy.md)

---

## 4. 项目宏观框架与硬架构红线

### 4.1 仓库顶层分区（具体文件名随迭代演进，不强行写死）

```text
DataPilot/
├── pyproject.toml / uv.lock / Dockerfile   # Python 3.12 + uv 依赖与后端镜像
├── deploy/                                 # 本地 PG 17 与测试数仓部署编排
├── docs/                                   # 调研资料、架构设计、ADR 与选型规范
├── scripts/                                # 本地冒烟、种子与评测脚本
├── src/datapilot/                          # 后端核心包（见下方模块边界）
├── web/                                    # 前端工作台与治理后台（REST/SSE/ChartSpec 与后端解耦）
├── evals/                                  # 评估集（dev_tuning 与 heldout_golden 严格隔离）
└── tests/                                  # 离线单元测试与实库集成测试
```

### 4.2 后端一级模块职责（`src/datapilot/`）

- `core/`：零外部框架依赖的全局契约类型（`DataObjectMeta`、`ChartSpec` 7 类图表与资格矩阵、`HarnessPolicy`、`UserContext`）、异常与鉴权安全模型。
- `agent/`：极简业务无关 2 节点（`model ⇄ tools`）ReAct 内核（LangGraph + 3 道硬刹车 + 0-Token 数字溯源）、固定 4 个通用原子 Tools（`retrieve_context` / `run_warehouse_sql` / `run_duckdb_sql` / `render_report_block`）。
- `semantic/`：本体/多路径 `routes[]`/三态可加性/通用业务规则模型、PG 混合检索（`pgvector` + `pg_trgm` + `value_anchors`）、轻量起草与 `draft-commit` 漂移联动标脏。
- `data/`：90% 通用 `sqlglot[c]` AST 硬护栏、10% 可插拔只读 `WarehouseAdapter`（Doris / MySQL）、不可变 Zstd Parquet 存储与无状态瞬时 `:memory:` DuckDB。
- `memory/`：`DataObject` 血缘管理（`record_object` / `get_object` / `list_session_objects`）。
- `llm/`：统一 OpenAI 兼容客户端与四角色解耦路由（`Reasoning` / `Fast` / `Embed` / `Judge`，支持 PG 模型配置池热切）。
- `observability/`：标准 OpenTelemetry (OTel) 接口埋点（`setup_telemetry` + `PostgresSpanExporter` 写入 `audit_traces.spans_json` 与 `sql_audit_logs`，可插拔 Langfuse）。
- `db/`：PostgreSQL 17 持久化底层（`psycopg3` 连接池 + SQLAlchemy 2.0 Core + Alembic `0001`–`0005` 迁移，22 张业务表）。
- `api/`：FastAPI REST/SSE 路由、`auth_store.py` / `rbac_store.py` / `chat_store.py`（由 `store.py` 薄门面聚合，纯 PG 实现）与管理员开户 + Cookie/CSRF 鉴权。

### 4.3 不可突破的架构与技术红线

1. **依赖方向铁律**：`core/` 零外部依赖；`agent/` 严禁直接 `import` Doris/MySQL 驱动或 FastAPI 对象；`data/guardrails/` 严禁写 `if engine == "doris"` 特判，引擎差异必须封装在 `data/adapters/`。
2. **数据与权限底线**：所有数仓查询必须走统一护栏（只读 AST、子查询包裹式 RLS、禁查列前置封锁、顶层 `AND` 裸列分区裁剪、三态可加性与防扇出）；数据源密码必须加密落库，严禁明文入库或入代码。
3. **技术栈一致性**：PostgreSQL 访问统一用 **SQLAlchemy 2.0 Core + `psycopg3`**（弃用 ORM，禁止混用 `asyncpg`）；编排仅用 `langgraph`（不引入重型 `langchain` 链封装）；可观测面向 **OpenTelemetry 标准接口**。
4. **可视化与 Skill 安全**：AI 仅输出经 Pydantic 校验的纯数据 `ChartSpec`（严禁生成含 JS 函数的 ECharts 配置以防 XSS）；后台上传/编辑的 Skill 严禁包含可执行 JS 或 Python 脚本。
5. **状态与进化底线**：中间查询结果落不可变 Parquet，DuckDB 现拉现毁不常驻内存；单次会话纠偏绝不自动修改全局语义层；评估集 `dev_tuning` 与 `heldout_golden` 严禁混用泄漏。

---

## 5. 编码规范

### 5.1 命名规范

- **类名**：大驼峰命名法（PascalCase），如 `ChartSpec`、`DorisAdapter`、`VersionReportModel`
- **方法/函数**：小写+下划线（snake_case），如 `run_warehouse_sql`、`get_track_list`
- **变量**：小写+下划线（snake_case），如 `project_id`、`base_url`、`query_id`
- **常量**：全大写+下划线（UPPER_SNAKE_CASE），如 `MAX_RETRY_COUNT`、`API_KEY`
- **私有成员**：默认单下划线前缀（仓储、服务、序列化器等，如 `_build_summary`、`self._repo`）；仅封装外部 HTTP 调用的客户端与推送类为彻底隐藏内部实现（避免子类覆盖/外部误用）才使用双下划线，如 `LlmClient.__wait_rate_limit`、`ImSender.__send`、`self.__tokens`

### 5.2 代码组织与类型要求

- **格式统一以 `ruff format` 为准**（与 CI 门禁完全一致）：顶层函数/类之间空两行，类内相邻方法之间空一行，方法/函数内部不留多余空行。
- **类型注解与行宽**：Python >= 3.12，所有函数与方法必须写完整参数和返回值类型注解（严格满足 `mypy` `disallow_untyped_defs = true`），单行长度上限 `100` 字符（见 `pyproject.toml`）。

---

## 6. 测试规范、分级审查与提交门禁

### 6.1 测试分层与测试方法

所有代码改动必须按模块性质补齐对应层级的自动化测试（完整体系见 `docs/09-datapilot-testing-and-review-strategy.md`）：

1. **L1 离线单元测试（`tests/unit/`，CI 必跑，零网络/秒级完成）**：
   - **架构红线测试**：通过 `tests/unit/test_architecture_boundaries.py` 自动检查模块 `import` 边界与禁用技术栈。
   - **护栏安全红队测试**（修改 `data/guardrails/` 必写）：直接运行真实 `sqlglot` 解析，覆盖写操作拦截、带 `OR`/`CTE`/`UNION ALL`/`LEFT JOIN` 的 RLS 穿透反例、禁查列侧信道、函数/OR 绕过分区裁剪、三态可加性与双事实表扇出。
   - **本地引擎实跑测试**（修改 Parquet/DuckDB/血缘必写）：使用 `pytest` `tmp_path` 真跑 Parquet 读写与瞬时 `:memory:` DuckDB 二次 Join 及血缘失效重算，不做虚假 Mock。
   - **契约与安全校验测试**：验证 Pydantic 拦截含 JS 函数的 `ChartSpec` / Skill 非法脚本，以及图表资格矩阵。
   - **Agent 内核测试（边界 Mock LLM）**：仅在 LLM/数仓外部边界注入轻量假对象（Fake/Stub），实测 5 类硬刹车、悬挂 `tool_calls` 终态归一、上下文预算与 `Fail-Closed` 拒答。
2. **L2 实库集成测试（`tests/integration/`，标记 `@pytest.mark.integration`）**：
   - 修改 `db/`、`semantic/`、`data/adapters/` 时运行，对接真实 PostgreSQL 17（`pgvector`）或 MySQL 验证迁移、连接池、断点续传、混合检索与只读超时。
3. **L3 黄金评测回归（`evals/`，标记 `@pytest.mark.eval`）**：
   - 调整语义层、提示词、护栏策略或核心 Skill 时运行，严格隔离 `dev_tuning` 与 `heldout_golden`，产出逐题 `fixed / broke` 翻转账本。

### 6.2 测试编写纪律

- **同步交付**：新增核心逻辑或修复 Bug 时，必须同步补充对应的测试（优先覆盖关键不变量、边界输入与安全失败路径）。
- **拒绝凑数与假测**：不为凑覆盖率写无意义的 getter/setter 废测试，也不要过度 Mock 导致测试脱离真实逻辑。
- **离线隔离**：未打 `integration` / `eval` 标记的测试严禁依赖公网、真实模型 API 或外部运行中的数据库实例。

### 6.3 提交前门禁与分级代码审查

每次提交代码改动前，必须按顺序通过以下全部离线检查（与 `.github/workflows/ci.yml` 保持一致）：

```bash
# 1. 同步锁定依赖
uv sync --locked

# 2. 代码规范与格式检查
uv run ruff check .
uv run ruff format --check .

# 3. 严格静态类型检查
uv run mypy

# 4. 离线单元测试与覆盖率（排除 eval 与 integration）
uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing
```

- **本地 AI 委托初审**：提 PR 前优先使用本地 OpenCodeReview 委托模式（`ocr delegate preview` + `ocr delegate rule`，自动读取 `.opencodereview/rule.json`）。**执行 `ocr` 审查时必须启动一个独立的只读子 Agent 负责审查**（避免自写自审产生盲区），由主 Agent 传入改动文件/diff 与 `ocr` 匹配的规则清单，待子 Agent 返回问题并修完所有 High/Critical 告警后再交人审。
- **红区重点标注**：PR 改动尽量控制在 400 行以内；触及红区（`data/guardrails/`、`data/adapters/`、沙箱、`core/security`、`agent/`、`db/`、CI/Dockerfile）时，必须在 PR 说明中交代改动点与对应测试验证证据。
- 禁止在代码、日志、测试样例或配置文件中硬编码任何真实密钥、Token 或数据库密码（CI 已启用 `gitleaks` 扫描）。
- 涉及架构、模块边界或核心技术选型调整时，同步更新 `docs/07-datapilot-architecture-decisions.md`（ADR）。
