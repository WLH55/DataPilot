# NVIDIA Auto-Ontology 与 NeMo Gym 常见问题与实战指南（Q&A）

> **关联调研报告**：[04-nvidia-auto-ontology-deep-research.md](./04-nvidia-auto-ontology-deep-research.md)  
> **文档说明**：本文整理了关于 `NeMo Gym 0.7.0` 定位，以及 `NVIDIA/auto-ontology` 适用场景、典型业务案例与实操接入方式的问答记录，便于快速选型与上手。

---

## Q1：NeMo Gym 0.7.0 是什么？这是面向企业的数据分析 Agent 吗？

**不是。** **NeMo Gym（`0.7.0`）并不是面向企业业务的数据分析 Agent**，而是英伟达 NeMo 生态中专门用来**评测和强化学习训练（RL Post-Training）大模型 / Agent 的底层“标准化考场与训练环境框架”**（开源仓库：[NVIDIA-NeMo/Gym](https://github.com/NVIDIA-NeMo/Gym) ，命名致敬了强化学习领域的 OpenAI Gym）。

可以用一句话分清二者的角色：
- **`NVIDIA Auto-Ontology`**：真正下场连接企业数据库、帮业务人员查数算指标的**“数据分析选手（Data Agent 语义底座）”**；
- **`NeMo Gym 0.7.0`**：把各类任务（写代码、做数学题、调工具查 SQL）封装成标准沙箱环境的**“考场 + 特训馆”**。

### 1. NeMo Gym 到底是干什么的？

在大模型时代，评测一个多步工具调用的 Agent 和用强化学习（如 **RLVR / GRPO 可验证奖励强化学习**）训练一个 Agent，本质上做的是同一件事：**给模型一道题 → 让它在环境里多轮调工具试错（收集轨迹 Rollout） → 用确定性程序判分（给出 `0` 或 `1` 的 Reward）**。

NeMo Gym 把这一过程拆成了三个解耦的微服务组件（底层基于 Ray 并发调度）：
1. **Model Server（策略模型层）**：被测试或被训练的大模型（如 `Nemotron-3.5` 或 `Claude`）。
2. **Agent / Environment Server（交互沙箱层）**：为每一道题拉起独立隔离的运行环境（例如每题一个独立 Docker 容器沙箱），让模型在里面多轮调用工具。
3. **Resources Server（判分裁判层 / Verifier）**：提供题库资源，并用**零大模型的确定性代码**给最终结果打分（例如在真实数据库上跑一遍预测 SQL 和标准答案 SQL，结果集完全一致得 `1.0` 分，否则 `0.0` 分）。

### 2. 为什么 `auto-ontology-eval` 要用 NeMo Gym 0.7.0？

在 `auto-ontology-eval` 源码（`responses_api_agents/auto_ontology_agent/`）中，英伟达接入 NeMo Gym 0.7.0 有**“一石二鸟”**的意图：

1. **当下用途：做严谨的大规模 A/B 消融考场**
   - 跑 BIRD（1,534 题）或 BEAVER 企业数仓时，借助 NeMo Gym 的并发调度、断点续跑（`--resume`）和统一裁判（`verify()`），可以确保对照组（只给原始 DDL，不给工具）和实验组（挂载 Auto-Ontology 本体检索）在**完全相同的数据库和判分规则**下公平对决。
2. **更深层意图：为自家开源小模型（Nemotron）收集强化学习训练轨迹**
   - 这也解释了 `Auto-Ontology` 的 ReAct 主循环（`loop.py:run_episode`）为何不用黑盒图框架、也不在 Prompt 中堆砌规则，而是写成纯 Python 单循环 + 代码护栏报错：接入 **NeMo Gym 0.7.0** 后，模型在本体图谱里每一步调 `retrieve`、被 `fanout` 扇出护栏打回后改写 SQL 的完整轨迹，**一字不改就能直接送进 `NeMo RL` 做 GRPO 强化学习后训练**，将 `Nemotron-3.5-30B-A3B`（单次仅激活 3B 参数的轻量模型）特训成原生精通企业本体问数的专精模型。

### 3. 对企业级 Data Agent（如 DataPilot）的选型结论

- **做企业应用开发，不需要部署 NeMo Gym**：NeMo Gym 偏重（强绑定特定 Python `3.13.14`、Ray 分布式集群与多容器沙箱），适合算法团队刷大规模榜单或做 RL 训模型。
- **只需吸收它的评测方法论**：在 `DataPilot` 中，直接用轻量级 `pytest -m eval` 复刻 `compare.py` 的三个核心机制——**① 双臂对照（裸表 vs 本体）**、**② 纯 SQL 结果集确定性判分（不用 LLM 当裁判）**、**③ 每次迭代输出 `fixed / broke` 逐题翻转账本**，即可低成本获得核心评测价值。

---

## Q2：NVIDIA/auto-ontology 是面向什么场景使用的？举个例子，怎么使用？

可以把 **`NVIDIA/auto-ontology`** 理解成：**在企业杂乱的真实数据库和 AI Agent 之间，自动修起的一座“带专家盖章的业务字典 + 防算错账护栏网关”**。

### 一、适用场景与边界

当企业的数据满足以下 **4 个特征中的任意 2 个以上** 时，就是它的核心主场：

1. **老库 / 大库缺乏文档和外键，“脏表”混杂**：
   企业数仓动辄上百张表，建表时未声明物理外键（FK），且同一库内新旧表并存（如 `customers` 与 `customers_archive` 归档表、`OLD_ORDERS` 与 `NEW_ORDERS`），全量表结构根本塞不进大模型单次 Prompt。
2. **业务黑话多，财务 / 核心经营指标容不得半点口径偏差**：
   业务问“上月净收入”或“活跃付费客户”，销售、运营、财务各有算法，必须把计算公式统一治理认证，让 AI 严格按认证口径计算，不能自由发挥。
3. **提问开放多变，传统固定报表覆盖不了**：
   业务每天都在追问新的组合维度（如“为什么宾州某款单品 6 月收入掉了？”），无法提前把所有 SQL 模板写死。
4. **公司内有多个 AI 工具 / Agent，需要共享同一套数据底座与权限**：
   研发用 Cursor / Claude Desktop，运营用网页聊天，内部业务系统有自研 Python Agent——统一接入一个 Auto-Ontology，**建一次本体、全公司 Agent 共用**，且按个人登录账号实时控制权限。

> **什么场景不需要用它？** 如果只有一两张字段命名规范的宽表，且只查固定的三五个日报指标，直接写固定 SQL 接口或轻量 BI 看板更快，无需引入整套本体框架。

---

### 二、实战例子：没有它 vs 有了它，查数差在哪？

假设一家零售企业的 PostgreSQL / 数仓中有 50 多张表，包含：
- `sales.invoices`（发票主表）、`sales.invoicelines`（发票明细表）
- `sales.customers`（当前客户表）、`sales.customers_archive`（未清理的历史归档客户表）
- `warehouse.stockitems`（商品表）、`application.cities`（城市表）、`application.stateprovinces`（州省表）
- **难点**：表与表之间大多未建外键，且库里**没有**广告投放花费数据。

#### 场景 1：业务总监提出跨 6 张表的财务问题
> **提问**：“2026 年 6 月，宾夕法尼亚州‘寿司卷造型 U 盘’的销售收入（Revenue）是多少？”

- **普通 Text-to-SQL 的常见翻车点**：
  1. **口径瞎猜**：分不清用订单预估价、发票主表总价还是明细表 `extendedprice`。
  2. **连错归档表**：误连到 `customers_archive` 历史备份表。
  3. **Join 翻倍事故（最致命）**：把发票主表和明细表一 `JOIN`，直接 `SUM(主表总金额)`，SQL 零报错，但一张发票有 3 行明细，算出的收入虚高 3 倍。
  4. **枚举值写错**：过滤条件写成 `WHERE state = 'PA'`，而库里存的是全称 `'Pennsylvania'`，查出 `0` 元。

- **Auto-Ontology 的完整处理过程**：
  1. **事前自动起草 + 专家盖章（只需做一次）**：
     - 系统自动采样 1,000 行数据，识破 `customers_archive` 是归档副本并剥离其主键被连资格；通过列值重叠 + 真实 `JOIN` 探针自动连出 `明细 → 发票 → 客户 → 城市 → 州省` 的关系图。
     - 财务人员在网页图谱中找到 `Invoice Line`（发票明细）术语，确认 **`Revenue = SUM(il.extendedprice)`** 无误，点击 **`Certify`（认证盖章）**。
  2. **事中零幻觉查数**：
     - AI 启动时手上没有任何表结构，先调 `retrieve` 查业务字典，一次性拿到：带 `[certified]` 盖章的收入公式、自动算好的 5 跳 Join 路径，以及州省列里的真实样本值 `'Pennsylvania'`。
     - 提交 SQL 时，底层四道确定性代码护栏自动核验：**表字段真实存在、未发生一对多 Join 聚合翻倍、过滤条件未落空**。
     - 最终向总监返回精确结果 **`$588.80`（来自 3 条发票明细）**，并附带完整可核对的 SQL、推理步骤与可视化图表。

#### 场景 2：总监紧接着追问一个库里根本没有的数据
> **追问**：“那这款寿司 U 盘 6 月份的广告投放回报率（ROAS）是多少？”

- **普通 AI**：硬找一个名字像费用的字段（如运费或折扣）胡乱相除返回一个假数字。
- **Auto-Ontology（通过 MCP 接入的 Agent）**：
  - 先调预检工具 `check_answerable`，系统返回 **`coverage: 0.5`**——明确指出：`Revenue` 和 `Product` 均有对应术语，但**全库没有任何业务术语覆盖 `"ad spend"`（广告花费）**。
  - Agent 诚实回复：*“我可以查出该商品 6 月的销售收入，但当前数据源没有广告投放花费记录，无法计算 ROAS。请问您需要先看销售收入，还是有其他投放数据库需要接入？”*

---

### 三、具体怎么使用？（三步实操指南）

框架已打包好 Docker Compose（生产环境支持 Kubernetes Helm），可直接按以下三步落地：

#### 第一步：配置 `.env` 连接模型与企业数据库

克隆仓库并复制配置模板：

```bash
git clone https://github.com/NVIDIA/auto-ontology.git
cd auto-ontology
cp .env.example .env
```

修改 `.env` 中的核心配置（默认对接 `build.nvidia.com` 的 NIM 接口，也可替换为企业内部任意兼容 OpenAI 接口的模型服务，如 vLLM / DeepSeek / OpenAI）：

```dotenv
# 1. 模型 API Key（也可分别配置 REASONING_* / EMBED_* 指向自建 OpenAI 兼容端点）
DEFAULT_MODELS_API_KEY=<YOUR_MODEL_API_KEY>

# 2. 要接入的企业源数据库连接串（支持 Postgres / MySQL / Snowflake / Databricks / ClickHouse / DuckDB 等 13 种引擎）
CONNECTION_STRINGS=postgresql://readonly_user:<DB_PASSWORD>@your-db-host:5432/erp_sales

# 3. Web 管理端登录账号与网关密钥
APP_URL=http://localhost:3000
AUTH_SECRET=<RANDOM_32_BYTE_SECRET>
POSTGRES_PASSWORD=<INTERNAL_PG_PASSWORD>
AUTO_ONTOLOGY_ADMIN_EMAIL=admin@company.com
AUTO_ONTOLOGY_ADMIN_PASSWORD=<ADMIN_PASSWORD>
```

一键构建并启动全套服务（拉起 `:3000` 前端网关、`:3001` 问数后端、`:3002` 编译服务与内置 PostgreSQL 17 + `pgvector`）：

```bash
docker compose up -d --build
```

#### 第二步：开启自动本体编译 + 业务专家“盖章认证”

1. 浏览器访问 `http://localhost:3000` 并使用管理员账号登录（也可在 **Settings → Connections** 中动态添加 Snowflake、MySQL、Databricks 等数据源，并配置正则白名单只扫核心表）。
2. 进入 **Settings → Management**，打开 **Semantic Compilation（语义编译）** 开关（若库中含手机号、邮箱等敏感字段，可同步开启 **PII Detection** 自动脱敏样本值）。
3. 等待后台提示 **Semantic compilation is ready**，即可在可视化图谱界面查看自动生成的业务术语与表关系。
4. **人工微调与认证**：数据工程师或财务专家检查核心业务术语（如 *Order*、*Customer*），补充业务同义词、修正关键指标 SQL 公式，点击 **Certify** 标记为权威认证。后续增量编译新表时，人工修改与认证的内容会受到保护不会被覆盖；若团队在 dbt / Cube 中已有成熟语义模型，也可在 **Settings → Import / Export** 直接导入 **Apache Ossie YAML**。

#### 第三步：按团队角色选择 3 种方式接入消费

**方式 1：业务 / 运营人员直接使用内置 Web Chat（零代码）**
登录 `http://localhost:3000` 在聊天框直接用自然语言提问，实时查看文字结论、可视化图表、可审计 SQL 及 CSV 导出结果。

**方式 2：挂载为 MCP Server，赋能 Cursor / Claude Desktop / 外部通用 Agent（推荐）**
启动零密钥的无状态 MCP 服务（端口 `:3003`）：

```bash
AUTO_ONTOLOGY_API_URL=http://localhost:3000 \
  uvx --from "git+https://github.com/NVIDIA/auto-ontology.git#subdirectory=mcp" auto-ontology-mcp
```

在 Cursor（`~/.cursor/mcp.json`）或任意支持 MCP 的客户端中配置：

```json
{
  "mcpServers": {
    "auto-ontology": {
      "url": "http://localhost:3003/mcp"
    }
  }
}
```

配置中无需填写任何密码——客户端会自动弹窗跳转至 Auto-Ontology 登录页完成 OAuth 授权，随后外部 Agent 即可按该员工权限调用 `check_answerable`、`search_terms`、`get_term_sql_attributes`、`ask_question` 等 9 个受控只读工具。

**方式 3：通过 REST API 嵌入企业自研系统（IM 机器人 / 自研 Data Agent）**
在 Web UI 右上角用户菜单 **API Tokens** 生成令牌，通过 HTTP SSE 流式接口获取结构化的回答、SQL 与结果数据：

```python
import json
import os
import requests

resp = requests.post(
    "http://localhost:3000/api/chat/completions",
    headers={"x-api-key": os.environ["AUTO_ONTOLOGY_API_TOKEN"]},
    json={"question": "上周已发货的订单有多少笔？总金额是多少？"},
    stream=True,
    timeout=900,
)
resp.raise_for_status()

for line in resp.iter_lines(decode_unicode=True):
    if not line or not line.startswith("data:"):
        continue
    payload = line.removeprefix("data:").strip()
    if payload == "[DONE]":
        break
    event = json.loads(payload)
    if event["type"] == "result":
        print("业务回答:", event["answer"]["response"])
        print("执行 SQL:", event["answer"]["sql_code"])
```
