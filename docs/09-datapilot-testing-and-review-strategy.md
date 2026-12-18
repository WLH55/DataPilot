# DataPilot 自动化测试与分级代码审查体系

> **设计目标**：让自动化测试与本地 OpenCodeReview 委托审查前置过滤掉 **80%+ 的格式、类型、依赖越界、常规 Bug 与低风险改动**，使人类审查精力 100% 聚焦在 **15%~20% 的红区高风险核心业务逻辑**，且**全程零第三方审查 API Key 成本**。

---

## 一、四层自动过滤漏斗

| 过滤层级 | 运行位置与工具 | 拦截什么问题 | 人类参与度 |
| :--- | :--- | :--- | :---: |
| **第 1 层：静态与架构红线** | 本地 + 云端 CI：`ruff`、`mypy`、`gitleaks`、`actionlint` + [test_architecture_boundaries.py](../tests/unit/test_architecture_boundaries.py) | 代码格式、类型错误、密钥泄露、模块跨层非法 `import`（如 `agent/` 直连数仓驱动、`db/` 误用 ORM 或 `asyncpg`） | **0 人工**（CI 自动打回） |
| **第 2 层：三类自动化测试** | 本地 + 云端 CI：`tests/unit/`、`tests/integration/`、`evals/`（`pytest -m eval`） | SQL 护栏安全红队、Parquet+DuckDB 血缘计算、ChartSpec 防 XSS、真实 PG/MySQL 集成、黄金集 `fixed/broke` 回归 | **0 人工**（机器实跑验证） |
| **第 3 层：AI 本地委托初审** | 本地开发机：**OpenCodeReview Delegation 模式**（`ocr delegate` + [.opencodereview/rule.json](../.opencodereview/rule.json)） | 复用当前 Coding Agent 模型，由 `ocr` 确定性选文件并匹配路径级规则，揪出空指针、连接泄漏、RLS 漏分支、吞异常、硬编码业务规则 | **先由 Agent 修完高危，人仅复核摘要** |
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
  - `tests/`、`docs/`、`web/`、`deploy/`、`AGENTS.md`、`README.md` 等常规测试、文档与页面样式改动

---

## 三、自动化测试建设清单（随模块开发同步补齐）

每开发一个核心模块，同步落对应测试（拒绝凑覆盖率的空壳测试）：

1. **L1 离线单测（`tests/unit/`，每次 PR 必跑，秒级）**
   - `test_architecture_boundaries.py`（已就绪）：AST 级强校验模块依赖铁律；
   - **SQL 护栏红队集**：覆盖 `DELETE/DROP`、用 `OR/CTE/UNION ALL/LEFT JOIN` 绕过 RLS、`DATE_FORMAT(dt)` 绕过分区、`AVG(比率)`、半可加指标按时间 `SUM`、双事实表直连扇出、禁查列侧信道探测；
   - **Parquet + 瞬时 DuckDB 血缘单测**：用 `tmp_path` 实跑跨表二次 Join 与局部失效重算；
   - **可视化与 Skill 安全单测**：校验 Pydantic 拒绝含 JS 函数的 `ChartSpec` 与图表资格矩阵；
   - **Agent 内核单测（Mock LLM）**：覆盖 5 类硬刹车、悬挂 `tool_calls` 终态归一与 Token 预算压缩。
2. **L2 实库集成测试（`tests/integration/`，`pytest -m integration`）**
   - Docker 拉起 PostgreSQL 17 (`pgvector`) 与 MySQL，验证 Alembic 迁移、`AsyncPostgresSaver` 断点暂停/恢复、混合检索与只读查询超时。
3. **L3 业务黄金回归集（`evals/`，`pytest -m eval`）**
   - 严格区分 `evals/datasets/dev_tuning/` 与 `evals/datasets/heldout_golden/`，输出逐题 `fixed / broke` 翻转账本与 5% 异常健康门禁。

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

1. **让 Coding Agent 执行委托审查**（直接说：“用 `ocr` 委托模式审查当前改动 / 审查相对 `master` 的改动”），Agent 会自动按 `ocr` 管道运行：
   ```bash
   # 确定性列出本次待审文件（工作区或相对 master）
   ocr delegate preview --format json
   ocr delegate preview --format json --from master

   # 按路径精准拉取 .opencodereview/rule.json 匹配到的审查规则
   ocr delegate rule --format json <待审文件路径...>
   ```
2. **先修再交人审**：由 Agent 根据规则清单逐文件检查并修复所有 High/Critical 级问题，并跑通全部本地离线门禁（`ruff` / `mypy` / `pytest`）；
3. **推送提 PR**：云端 CI 自动跑确定性测试 + `pr-risk-triage.yml` 生成红黄绿清单，你只需逐行审查红区文件即可。
