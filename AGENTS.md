# AGENTS.md

本文件是 **DataPilot** 仓库的最高优先级协作与工程规范，所有 AI Agent 与开发者在分析、设计、编码与评审时必须严格遵守。

---

## 1. 沟通与表达规范

- **语言**：面向用户的叙述默认使用简体中文；代码、命令和技术标识保持英文。
- **结构**：先给**影响与结论**，再给**行动、待决策和必要证据**；没有对应内容就省略。
- **降噪**：技术细节只保留对理解结论、判断风险或复现结果有帮助的部分。
- **说人话与先举例（硬约束）**：
  1. **禁造黑话、现用现译**：严禁使用未解释的技术黑话或生造复合词（如“非空末端对象表”“物理沙箱”“静默截断”“半可加”）；首次出现任何工程/业务概念时，必须当场用一句生活化大白话讲清“干嘛用、解决什么问题”，再在括号里附英文标识；同一概念全对话统一叫法，绝不中途换名字。
  2. **先举具体例子，再讲抽象规则**：解释机制、Bug 或方案权衡时，**必须主动配 1 个具体例子**（如 3~4 行真实数据表、真实 SQL、或“修前/修后用户屏幕实际看到的画面对比”），严禁先抛抽象术语等用户反问“听不懂”才补例子。
  3. **不话说一半**：提到“加注释”“按优先级截断”“分 N 张表”“套模板”时，必须直接给出真实长相（完整注释原文、具体表字段、样例 JSON/提示词），不留悬念。
  4. **提问与选项必须自包含**：在向用户发起设计选择题或追问前（含 `/grill-me` 与 `ask_question`），选项里出现的每个新概念必须已在上方用大白话 + 例子讲透，绝不把未解释的概念直接塞进选项让用户盲选。
  5. **遇反问先拆底层再回主线**：若用户追问“什么意思 / 有意义吗”，先正面拆解最底层的“为什么需要它 + 具体反例/正例”（必要时坦诚质疑并删繁就简），讲透后再推进下一步。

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

DataPilot 是面向企业级只读数仓（**Apache Doris + MySQL**）的智能问数与分析报告 Data Agent。

涉及架构边界、模块职责或技术选型时，必须先查阅以下单一事实源文档（不凭空猜测）：
- 整体七层架构：[docs/06-datapilot-architecture-design.md](docs/06-datapilot-architecture-design.md)
- 项目结构框架与技术选型：[docs/08-datapilot-project-structure-and-tech-stack.md](docs/08-datapilot-project-structure-and-tech-stack.md)
- 语义层总体设计与 Q&A：[docs/10-semantic-layer-design-draft-and-qa.md](docs/10-semantic-layer-design-draft-and-qa.md)
- Agent 问数与分析层总体设计与 Q&A：[docs/12-agent-layer-design-and-qa.md](docs/12-agent-layer-design-and-qa.md)
- 开发工程与技术语法 Q&A：[docs/11-dev-engineering-qa.md](docs/11-dev-engineering-qa.md)

- **设计 & 开发 Q&A 沉淀**：在架构设计或代码审阅讨论中，遇到值得日后查阅的问答，主动提议或按用户要求以大白话精简沉淀到对应文档——架构/业务设计取舍记入专题设计文档的 Q&A 章节（语义层记入 [docs/10-semantic-layer-design-draft-and-qa.md](docs/10-semantic-layer-design-draft-and-qa.md)，Agent 层记入 [docs/12-agent-layer-design-and-qa.md](docs/12-agent-layer-design-and-qa.md)），Python/框架/数据库/测试等开发工程问题统一记入 [docs/11-dev-engineering-qa.md](docs/11-dev-engineering-qa.md)，方便后续查阅。

---

## 4. 项目宏观框架与硬架构红线

### 4.1 仓库顶层分区（具体文件名随迭代演进，不强行写死）

```text
DataPilot/
├── pyproject.toml / uv.lock / Dockerfile   # Python 3.12 + uv 依赖与后端镜像
├── deploy/                                 # 本地与单机部署编排
├── docs/                                   # 调研资料、架构设计与选型规范
├── skills/                                 # 出厂内置技能库（图表模板 + 分析 SOP），与 PG 后台热更新版叠加
├── sandbox/                                # 按需隔离的无网络 Python 代码沙箱镜像（与主后端分离）
├── src/datapilot/                          # 后端核心包（见下方模块边界）
├── web/                                    # 前端工作台与治理后台（REST/SSE/ChartSpec 与后端解耦）
├── evals/                                  # 评估集（dev_tuning 与 heldout_golden 严格隔离）
└── tests/                                  # 离线单元测试与实库集成测试
```

### 4.2 后端一级模块职责（`src/datapilot/`，细节随迭代演进）

- `core/`：全局契约类型、异常与鉴权安全模型（零外部框架依赖）。
- `agent/`：业务无关的智能体编排内核、策略与通用工具。
- `semantic/`：业务语义模型、检索、起草、漂移/对账与事件采集。
- `data/`：通用 SQL 护栏、可插拔只读数仓适配器、结果存储与隔离计算。
- `memory/`：数据对象血缘与个人/部门偏好管理。
- `llm/`：统一模型客户端与多角色路由。
- `observability/`：基于 OpenTelemetry 的统一埋点与审计。
- `evolution/`：离线反馈分析、提案审批与回归发布。
- `db/`：PostgreSQL 持久化层与表结构迁移。
- `api/`：对外接口、办公入口与只读 MCP 服务。

### 4.3 不可突破的架构与技术红线

- **已由代码/工具强制拦截**（详见 [tests/unit/test_architecture_boundaries.py](tests/unit/test_architecture_boundaries.py) 与 CI Gitleaks）：`core/` 依赖白名单；`agent/` 禁直连数仓驱动/DB/FastAPI；`data/guardrails/` 禁写 `doris`/`mysql` 分支及导入适配器；全局禁用 `asyncpg`、`sqlalchemy.orm`、重型 `langchain`；`skills/` 禁可执行脚本与 JS formatter；`web/src/` 禁 `eval`/`new Function`/`dangerouslySetInnerHTML`；禁硬编码密钥/Token/密码。
- **需随业务设计持续落实与评审**：数仓查询必经统一只读护栏（AST、RLS、敏感列、分区裁剪、三态可加性、防扇出）；数据源密码加密落库；AI 仅输出纯数据 `ChartSpec`；中间结果落不可变 Parquet、DuckDB 不常驻内存；单次纠偏不自动修改全局语义层；评估集 `dev_tuning` 与 `heldout_golden` 严禁混用泄漏。

---

## 5. 编码规范

- **命名、格式与类型注解**均由 [pyproject.toml](pyproject.toml) 强制检查（`ruff check` 含 `N` 命名规范、`ruff format --check` 行宽 100、`mypy` `disallow_untyped_defs = true`），不再在此重复细则。
- **私有成员约定**（工具不强制）：默认单下划线前缀（如 `_build_summary`、`self._repo`）；仅封装外部 HTTP 调用的客户端与推送类为隐藏内部实现才用双下划线（如 `LlmClient.__wait_rate_limit`、`self.__tokens`）。

---

## 6. 验证与提交门禁

每次提交代码改动前，优先运行一键本地验证脚本生成风险分级与证据单（与 `.github/workflows/ci.yml` 及 `.github/risk-rules.json` 保持一致）：

```bash
uv run python scripts/verify.py
```

等价分步命令（`verify.py` 内部按顺序执行以下离线检查，并输出红/黄/绿分级与有效变更行数告警）：

```bash
# 1. 代码规范与格式检查
uv run ruff check .
uv run ruff format --check .

# 2. 严格静态类型检查
uv run mypy

# 3. 离线单元测试与覆盖率（排除 eval 与 integration）
uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing
```

- **实证优先与按风险评审**：`scripts/verify.py` 与 CI 全绿前禁止拉起子 Agent 评审。`risk:green` / `risk:yellow` 改动凭证据单直接交人工审核；仅当触及 `risk:red` 文件时，才按需拉起独立子 Agent，且只审机器判不了的**业务语义偏差与隐蔽边界**，不评格式和风格。
- **踩坑下沉铁律**：每修完一个线上或返工 Bug，优先将其沉淀为 `tests/unit/test_architecture_boundaries.py` 静态门禁、回归测试或护栏用例；只有工具实在拦不住的软约束才写入 `AGENTS.md`。
- **变更体积告警**：单次改动有效增删总行数（排除锁文件与 `docs/assets/`）超过 `400` 行时，`verify.py` 与 PR 分流会发出拆分告警（仅提醒，不阻断）。
- 禁止在代码、日志、测试样例或配置文件中硬编码任何真实密钥、Token 或数据库密码（CI 已启用 `gitleaks` 扫描）。
