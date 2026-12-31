# DataPilot 开发工程与技术语法 Q&A

> **文档定位**：专门沉淀在编码与代码审阅过程中遇到的 Python、Pydantic v2、SQLAlchemy Core、PostgreSQL、Alembic、`pytest`、`uv` 等开发工程问题与大白话解答（与 [10-semantic-layer-design-draft-and-qa.md](./10-semantic-layer-design-draft-and-qa.md) 的业务架构与语义层设计 Q&A 分工互补）。  
> **记录原则**：大白话 + 项目真实代码/业务举例，只留日后翻阅真正用得上的核心理解。

---

### Q1：什么叫 IANA（时区）？为什么不能写 `"UTC+8"`？

- **IANA** 是国际互联网号码分配机构，维护全球统一的**标准时区名清单**，例如 `"UTC"`、`"Asia/Shanghai"`、`"America/Los_Angeles"`。
- **为什么不能随便写 `"UTC+8"` 或 `"美西时间"`**：欧美地区有**夏令时**——洛杉矶冬天是 `UTC-8`，夏天会变成 `UTC-7`。如果写死偏移量 `UTC-8`，夏天就会算错 1 小时；填标准 IANA 名字 `"America/Los_Angeles"`，Python 标准库 `ZoneInfo` 会自动算准夏令时。

---

### Q2：`^[a-z][a-z0-9_]{0,63}$` 这个正则是什么意思？

拆成 4 块看：
- `^`：必须从字符串**最开头**开始匹配；
- `[a-z]`：第 1 个字符必须是**小写英文字母**；
- `[a-z0-9_]{0,63}`：后面跟 **0 到 63 个**小写字母、数字或下划线 `_`；
- `$`：必须到这里**结束**（不能多出空格或其他符号）。

一句话：**全小写、字母开头、只允许字母/数字/下划线、总长度 1~64 位**（合法：`ad_spend`、`roas_7d`；非法：`AdSpend`、`1spend`、`ad-spend`）。

---

### Q3：`class _StrictModel(BaseModel): model_config = ConfigDict(extra="forbid")` 是什么语法？

这是 **Pydantic v2**（Python 数据校验库）的写法：
- 继承 `BaseModel`：创建对象时自动校验每个字段的类型和必填项。
- `model_config = ConfigDict(...)`：配置这个模型的校验规则。
- `extra="forbid"`：**严禁传入未定义的多余字段**。假如模型只定义了 `name`，别人手滑传成 `{"name": "花费", "nmae": "拼错了"}`，默认情况 Pydantic 会悄悄丢掉 `nmae`；加上 `extra="forbid"` 后会立刻报错，把拼写错误拦在门口。
- 前缀下划线 `_StrictModel` 表示模块内部公共基类，8 种语义资产模型继承它就能复用同一套严格规则。

---

### Q4：`CodeStr = Annotated[str, StringConstraints(...)]` 和 `Annotated[str, AfterValidator(...)]` 是什么语法？

```python
CodeStr = Annotated[str, StringConstraints(pattern=CODE_RE)]
NonEmptyStr = Annotated[str, AfterValidator(_validate_non_empty)]
```

- **`Annotated[基础类型, 附加规则]`**（Python 标准库语法）：意思是“它本质上还是 `str`，但我给它贴了一张额外的安检标签”。
- **`StringConstraints(pattern=CODE_RE)`**：Pydantic 内置规则，要求字符串匹配正则 `CODE_RE`。
- **`AfterValidator(函数)`**：Pydantic 内置规则，先确认它是字符串，**之后**自动调用自定义校验函数（如 `_validate_non_empty` 去掉首尾空格并拦住空串）。
- 起类型别名是为了做成“可复用乐高积木”，8 种资产里只要标注 `table_ref: TableRefStr` 就自动带校验，不用到处复制粘贴。

---

### Q5：`AssetStatus = Literal["active", "disabled"]` 是什么语法？

- `Literal[...]`（字面量类型）表示：**这个值只能是方括号里写死的这几个字符串之一**。
- 如果误写成 `"enabled"` 或 `"deleted"`，静态检查（`mypy`）和运行时（Pydantic）都会当场报错拦住，相当于“超轻量的枚举”。

---

### Q6：复合外键 `(domain_code, release_id) -> semantic_domain_releases(domain_code, id)` 是什么意思？怎么防串包？

假设快照表 `semantic_domain_releases` 里有两条记录：
- `id = 1, domain_code = "realtime"`（实时看板的快照）
- `id = 2, domain_code = "monthly_report"`（经营月报的快照）

- **如果只用单列外键** `release_id -> id`：万一某段代码或人工 SQL 误往指针表插了 `domain_code = "realtime", release_id = 2`，数据库只查 `id = 2` 存不存在，于是放行——**实时看板就串包读到了经营月报的口径**。
- **改成复合外键**（两列捆绑核对）：数据库会检查快照表里是否**同一行同时满足** `domain_code = 'realtime'` 且 `id = 2`。查不到直接拒绝写入，从数据库层根治串包。

---

### Q7：什么是“嵌套结构 / 内层旧字段”？`ignore_extra=True/False` 与 `_strip_unknown_nested` 怎么防止历史快照崩掉？

- **什么是嵌套结构**：字典里的某个字段又套着子列表和子字典（如指标 `metrics` 里的 `routes` 列表、关联边 `joins` 里的 `on` 列表）。
- **`ignore_extra` 开关的作用**（函数签名里 `*` 后的参数必须写参数名调用）：
  - **保存新数据时**传 `ignore_extra=False`：开启 `extra="forbid"`，外层内层只要多出不认识的字段就严格报错。
  - **读历史快照时**传 `ignore_extra=True`：先用 `_strip_unknown_nested` 剔除 `routes` / `on` 里的旧字段，再让 Pydantic 用 `extra="ignore"` 忽略顶层旧字段。
- **时间线例子（为什么一定要这么做）**：
  - **2026 年 12 月**：指标的 `Route` 上有个字段叫 `legacy_priority`（优先级），当时发布了不可修改的 `v1` 快照，里面存了：
    ```json
    {
      "code": "ad_spend",
      "routes": [{ "table_ref": "doris_main:tianji_bi.ads_daily", "expression": "SUM(cost)", "legacy_priority": 99 }]
    }
    ```
  - **2027 年 6 月**：觉得没用，从代码 `MetricRoute` 里删掉了 `legacy_priority`。
  - **2027 年 7 月**：老板要回看或回滚到 `v1` 快照。如果读 `v1` 时还开着严格模式，程序一看到 `legacy_priority` 就直接报错打不开 `v1`；因为有了 `ignore_extra=True` + `_strip_unknown_nested`，程序会自动把已废弃的 `legacy_priority` 悄悄跳过，正常把 `v1` 打开。

---

### Q8：Alembic 迁移脚本（`upgrade` / `downgrade`）是什么？比自己手写执行 SQL 有什么优点？

**大白话：Alembic 就是“数据库表结构的 Git 版本控制”。**
- 每个改表变更写成一个带编号的 Python 脚本（如 `rev_0001_semantic_asset_store.py`），包含 `upgrade()`（往前建表/加列）和 `downgrade()`（往回撤回）；数据库里的 `alembic_version` 表会自动记录当前库升到了第几版。
- **比手敲 SQL 的 4 个优点**：
  1. **多环境 100% 一致**：本地、同事电脑、CI 临时库、生产库统一执行 `uv run alembic upgrade head`，绝不会出现“本地加了列，上线忘了执行 SQL”；
  2. **变更历史可追溯**：表结构怎么一步步演进的全部进 Git；
  3. **可回退**：改错时跑 `uv run alembic downgrade base`（或 `-1`）即可撤回；
  4. **自动化测试开箱即用**：测试启动时自动建好空库表结构，顺带把迁移脚本本身也测了。

---

### Q9：PostgreSQL `INSERT ... ON CONFLICT (asset_type, asset_key) DO UPDATE` 是什么意思？为什么不先 `SELECT` 再判断？

大白话：**“尝试插入这条资产；如果发现 `(asset_type, asset_key)` 身份证已存在，就别报错，改成原地更新它的内容并刷新修改人和修改时间（保留原来的启用/停用状态）。”**（俗称 **UPSERT**）。

- **为什么不先 `SELECT` 再决定 `INSERT` 还是 `UPDATE`**：
  1. 少一次数据库网络往返；
  2. **防并发撞车**：两个人同时保存同一条新指标时，先查再插会导致两人都以为“不存在”，一起 `INSERT` 其中一人报错；单条 `ON CONFLICT DO UPDATE` 由数据库原子执行，绝不撞车。

---

### Q10：为什么 `upsert_asset()` 更新时不自动把 `status` 改回 `'active'`，而要单独提供 `enable_asset()`？

- **防误复活事故**：如果改内容顺手把 `status` 设回 `'active'`，管理员或批处理脚本只是想给一条已停用的规则改句备注，就会不小心把它复活并在下次发布时溜进线上。
- **定稿做法**：把“改内容”和“改状态”彻底拆开——`upsert_asset()` 仅首次新增时设 `status='active'`，更新已有记录保留原 `status`；恢复启用统一走显式的 `enable_asset()`（与 `disable_asset()` 成对对称，找不到抛 `NotFoundError`，同状态重复操作幂等）。业务取舍详见 [10 号文档 Q31](./10-semantic-layer-design-draft-and-qa.md)。

---

### Q11：数据库不是默认就是“可重复读（`REPEATABLE READ`）”吗？

**这是经典踩坑：MySQL 和 PostgreSQL 的默认值不同。**
- **MySQL（InnoDB）** 默认是 **`REPEATABLE READ`（可重复读）**；
- **PostgreSQL** 默认是 **`READ COMMITTED`（读已提交）**！

在 PG 默认的 `READ COMMITTED` 下，同一笔事务里第 1 秒查完 `tables`、第 2 秒同事提交了一条新指标、第 3 秒再查 `metrics`，就会看到同事刚提交的新数据，打出**“半旧半新”的撕裂快照**。所以在 `publish()` 里必须显式设成 `REPEATABLE READ`，让 PG 在事务第一次读时拍一张“定格照片”，整个打包过程数据完全一致。

---

### Q12：`UniqueViolation` 和 `40001 SerializationFailure` 分别什么时候出现？

都是在两人同时并发操作同一个模块时，PG 帮我们拦住事故抛的错误：
1. **`UniqueViolation`（错误码 `23505`）—— 两人同时点“发布”**：A、B 同时看到当前是 `v1`、都算出下一版是 `v2`。A 先插入提交，B 再插入撞上 `UNIQUE (domain_code, version)` 触发报错。
2. **`SerializationFailure`（错误码 `40001`）—— 一人在发布，另一人同时在回滚**：A 在 `REPEATABLE READ` 下打包发布准备改指针表这一行时，B 先一步把同一行指针回滚改掉了并提交。A 最后去改这一行时，PG 发现行已被改过，强制报错中止 A，防止覆盖 B 的回滚。

`store.py` 会把这两种冲突统一回滚（不留半成品快照），并转成清晰的 `PublishError("并发发布冲突，请重试")`。

---

### Q13：`@pytest.mark.parametrize(...)` 是什么意思？`pytest` 日常怎么用？

- **`@pytest.mark.parametrize("bad_part", ["", "a|b", "a:b", "a b"])`**：参数化测试。不用复制粘贴 4 个测试函数，pytest 会自动把这 1 个函数用 4 个值各跑一遍，并精准报出哪一个值失败（例如 `[a:b]`）。
- **`pytest` 最常用的 3 件事**：
  1. **写用例**：文件叫 `test_*.py`，函数叫 `test_*()`；用原生 `assert` 断言结果，用 `with pytest.raises(错误类型):` 断言报错。
  2. **夹具 `@pytest.fixture`**：如 `tests/conftest.py` 里的 `pg_engine`，负责测前建连接/清表、测后自动关闭；测试函数把夹具名放进参数列表就能自动拿到。
  3. **常用命令**：
     - 全套离线测试：`uv run pytest -m "not eval and not integration"`
     - 单个文件：`uv run pytest tests/unit/test_semantic_assets.py`
     - 按关键词跑并看详情：`uv run pytest -k "rollback" -v`

---

### Q14：`pyproject.toml` 和 `uv.lock` 分别是什么、日常怎么使用？

打个比方：
- **`pyproject.toml` = 你手写的“采购清单”**（写大范围，比如“我要 `pydantic>=2.11`”，同时放项目名、Python 版本、`ruff`/`mypy`/`pytest` 的工具配置）；
- **`uv.lock` = 机器自动生成的“精确进货小票”**（把每个包以及它内部依赖的所有子包，精确锁死到具体版本号和文件校验哈希，比如 `pydantic==2.14.4`）。

日常 3 个真实使用场景：
1. **换电脑或 CI 拉代码装环境**：`uv sync --locked`——严格按 `uv.lock` 装出一模一样的环境，防止“我电脑上能跑、同事/线上报错”。
2. **新增依赖包**：在 `pyproject.toml` 加好包（或直接跑 `uv add pydantic`），再跑 `uv lock` 自动更新 `uv.lock`，然后两个文件**一起提交进 Git**。
3. **运行项目命令**：`uv run pytest`、`uv run ruff check .`、`uv run alembic upgrade head`——不用自己手动激活虚拟环境，`uv run` 自动用项目 `.venv` 里的正确版本执行。

---

### Q15：`@dataclass(frozen=True, slots=True)` 和继承 Pydantic `BaseModel` 有什么区别？

一句话区分：
- **`BaseModel`（Pydantic）** = **带全身安检门的包裹**（放在系统**大门口**，校验外部脏数据、做 JSON 互转）；
- **`@dataclass(frozen=True, slots=True)`** = **轻量只读的内部托盘**（在系统**内部**传递已经校验过的数据，零重复安检、省内存、防误改）。

三个参数的意思：
- **`@dataclass`**（Python 标准库内置）：自动生成 `__init__`、打印格式与相等比较，省掉手写 `self.xxx = xxx`。
- **`frozen=True`**：冻结为只读不可改（后续写 `stored.status = "disabled"` 会直接报错）。
- **`slots=True`**：只给声明的字段留固定格子（不建内部属性字典），省内存、读写快，还禁止乱挂未声明的新属性。

在 DataPilot 里的分工：
- **用 `BaseModel`**：8 种语义资产、`ReleasePackage`（要防外部填错、要和 PostgreSQL JSONB 互转）；
- **用 `@dataclass(frozen=True, slots=True)`**：`StoredAsset`、`ReleaseSnapshot`、`ReleaseSummary`、`AssetRecord`（内部 `asset` 已经过 `BaseModel` 校验，外层 `id`、`updated_by`、`updated_at` 都是自己查库组装的，再套 `BaseModel` 等于进候机厅后重复过安检）。

---

### Q16：只读影响面分析（`impact.py`）和“BFS 防环遍历”是干嘛的？

- **一句话大白话**：它就像**“拆承重墙之前的拍片体检”**。准备停用一张表、删/改一个字段、或修改核心指标公式前，提前查出“会波及到哪些下游模块、连表、指标、规则和黄金 SQL”，防止改一处炸一片；**只读**指只查清单不改库。
- **直接依赖 vs 传递依赖（以 `tianji_bi` 停用 `ads_daily` 表为例）**：
  - **直接影响（`direct=True`）**：绑定它的模块、它底下的字段/编码翻译、连到它的 `join`（左或右表）、路由引用它的单表指标 `ad_spend`、绑它的规则，以及 SQL 里写了 `FROM ads_daily` 的黄金 SQL 案例。
  - **传递影响（`direct=False`）**：复合指标 `roas` 没直接写表名，但依赖 `ad_spend`，顺藤摸瓜标成传递受波及（若还有上层指标 `net_profit` 依赖 `roas`，继续往外传）。
- **什么是“BFS 防环遍历”**：
  - **BFS（广度优先搜索）** = 像水波纹一样一圈圈往外找（先找第 1 圈直接依赖，再找第 2 圈传递依赖）。
  - **防环（`visited` 集合）**：万一编辑区手误录了循环依赖（指标 A 依赖 B，B 又依赖 A），用 `visited` 记着已查过的指标，每个最多扩一次，防止程序死循环卡死。

---

### Q17：`pytest` 输出的“覆盖率 94%”是什么意思？不是 100% 代表有测试失败吗？

- **不是有测试失败！** `78 passed` 明确表示 78 条测试 **100% 全部通过，0 失败**。
- **覆盖率是什么意思**：跑完所有测试时，你写的业务代码里**有多少比例的代码行被真正执行到过**（如总共 100 行代码，执行到 94 行，覆盖率就是 94%；`--cov-report=term-missing` 会标出没走到过的行号）。
- **为什么不强求 100%**：94% 已经非常优秀（核心代码通常 80%–90% 就很扎实）。剩下的 ~6% 多是极难触发的防御性报错分支或命令行兜底分支；为了凑 100% 硬写大量刻意伪造的测试反而性价比低、容易变脆，核心业务逻辑与边界测到位即可。

---

### Q18：还没到 AI 生成 SQL，为什么 `linter.py` 要做“SQL 语法安全白名单与列/表提取”？

- **源头里早就有 SQL**：语义层 8 种资产配置里本身存了 **8 处**管理员或 YAML 填进去的 SQL（3 处完整查询：`table.view_sql`、`metric.reference_sql`、`verified_query.sql`；5 处条件/公式表达式：`table.default_filter`、`join.extra_condition`、`metric.routes[].expression`、`metric.routes[].filter`、`rule.sql_condition`），将来会被 AI 照抄或拼进查询。
- **防什么坑**：
  1. **防手滑语法错**：如漏写右括号 `SUM(cost_micros / 1000000.0`，发布前红灯拦住；
  2. **防危险语句与逃逸注入**：`parse_safe_query` 只放行单条只读查询（拦 `DROP`/`DELETE`/`SLEEP` 等）；`parse_safe_expression` 把表达式包在 `SELECT (...)` 解析，拦住 `1=1) UNION SELECT ...` 这类括号逃逸；
  3. **防隐私列偷跑进公式**：用 `extract_single_table_columns` 拆语法树抠出真实引用的列名，撞上 `pii`/`confidential` 直接拦下；
  4. **供影响面分析复用**：`impact.py` 复用 `extract_table_refs`（自动忽略 CTE 临时名）和列提取工具，找出停用某表/列会波及哪些黄金 SQL 和指标公式。
- **两道安检分工**：`linter.py` 守**源头**（防坏 SQL 写进业务字典）；后续 `data/guardrails/` 守**出口**（防 AI 现写的 SQL 出错或越权）。

---

### Q19：为什么 `publish()` 要在 `REPEATABLE READ` 单事务里先体检再打包，且复用同一份 `records`？

- **红牌拦、黄牌放**：读出 `records` 后立刻跑 `lint_domain_records(domain_code, records)`——只要有红牌 `error`（如语法错、引用 PII 列）直接抛 `PublishError` 退出事务（快照表和指针表 **0 写入**）；只有黄牌 `warning`（如指标漏填 `unit`）则照常打包发布 `vN`。
- **堵死“时间差漏洞（TOCTOU）”**：如果把“体检”和“打包发布”拆成两次读库，可能第 1 次查库体检全绿，5 毫秒后同事保存了一条引用 PII 列的坏指标，第 2 次查库打包就把坏指标打进了 `v2` 上线（相当于过完安检门后被塞进违禁品）。
- **现在怎么堵死**：`REPEATABLE READ` 保证一次读出的是同一瞬间的定格数据，且体检和打包共用内存里的**同一份 `records`**，中间不回库重读——体检过的是哪份数据，打进快照的就是一字不差的那份数据。

---

### Q20：为什么用 `PyMySQL` 能同时连 MySQL 和 Doris？它支持哪些引擎？超时与内存上限是写死的吗？

- **为什么一份 `PyMySQL` 通吃 MySQL 和 Doris**：Apache Doris 在设计时就 **100% 兼容了 MySQL 的网络通信协议**（Doris FE 的 `9030` 端口对外交互协议与 MySQL 完全一致）。同时 `PyMySQL` 是纯 Python 实现、零 C 编译依赖，跨 Windows/Linux/Docker 最稳，对 Doris 协议回包细节的实战兼容性好于部分 C 扩展或异步 `aiomysql`。
- **支持与不支持哪些数据库引擎**：
  - **支持**：所有兼容 MySQL 协议的引擎，包括 **MySQL、MariaDB、Apache Doris、StarRocks、TiDB、OceanBase（MySQL 模式）**。
  - **不支持（怎么扩展）**：ClickHouse、PostgreSQL / Greenplum、Snowflake、Trino 等不走 MySQL 协议的数仓连不了；项目专门抽象了统一基类 `WarehouseAdapter`，未来新增其他引擎只需在 `src/datapilot/data/adapters/` 下新增对应适配器文件，上层同步与问数逻辑无需改动。
- **超时与内存上限并非写死**：代码里的 Doris `30s` / `2GB` 和 MySQL `15s`（`15000ms`）只是管理员未填写时的**出厂安全保底默认值**。实际运行时每个数据源都从 PostgreSQL `warehouse_datasources.options`（JSONB）动态读取各自独立的超时、内存上限和 Doris `workload_group`（通过 CLI 或后续后台页面随时修改，无需改代码发版）。

---

### Q21：为什么把 `WarehouseSyncStore` 拆成独立类，而不全部塞进 `SemanticAssetStore` 或用 Mixin 继承？

- **控制单文件审阅体积**：把 8 种语义资产 CRUD/发布/YAML（约 780 行）和数仓数据源加密/表同步/水位线（约 600 行）全塞进一个 `store.py` 会迅速膨胀到 1,400–2,000 行，人类逐行代码审阅负担重。
- **不用 Mixin（混入类）继承而直接拆独立类**：Mixin 只是为了把多个小文件的方法“拼回同一个大类”，会引入多继承跳转心智负担；而“语义资产与发布（`SemanticAssetStore`）”与“数仓连接与同步（`WarehouseSyncStore`）”本来就是两条职责清晰的边界——各自持有一个 `AsyncEngine`、按需实例化，文件薄、边界明晰、互不干扰（`WarehouseSyncStore` 单向复用 `store.py` 极少量行转换工具，零循环依赖）。

---

### Q22：`Index(..., text("LOWER(COALESCE(column_name, ''))"), unique=True, postgresql_where=text("status = 'incompatible'"))` 是什么索引？为什么和 MySQL 不一样？

这是 **PostgreSQL** 独有的组合写法：**局部唯一索引（Partial Unique Index）+ 函数表达式索引（Expression Index）**（见 `src/datapilot/db/tables.py` 的 `uq_semantic_drift_issues_active`），翻译成原生 SQL 为：

```sql
CREATE UNIQUE INDEX uq_semantic_drift_issues_active
ON semantic_drift_issues (asset_type, asset_key, table_ref, LOWER(COALESCE(column_name, '')))
WHERE status = 'incompatible';
```

拆成 3 个和 MySQL 不同的点看：
- **`postgresql_where=text("status = 'incompatible'")`（只管红灯，不管历史绿灯）**：只对尚未修好的活跃红灯行检查唯一性——定时巡检反复跑不会插重复红灯，修好改成 `resolved` 后就退出该索引，以后同一列再出故障还能新记一条，历史审计记录互不打架。**MySQL 不支持 `CREATE UNIQUE INDEX ... WHERE ...`**，通常只能靠加辅助列（如 `1 / NULL`）绕弯模拟。
- **`COALESCE(column_name, '')`（堵住 `NULL != NULL` 漏洞）**：整表被删时 `column_name` 为 `NULL`，而 SQL 标准里两个 `NULL` 互不相等，直接建唯一索引会拦不住重复的“整表缺失”行；用 `COALESCE` 把 `NULL` 转成 `''` 就能稳稳去重（PG 可直接在索引里写表达式，不必像老版本 MySQL 那样额建虚拟生成列）。
- **`LOWER(...)`（补齐大小写差异）**：MySQL 默认不区分大小写（`'CostMicros'` 等同 `'costmicros'`），而 PostgreSQL 的 `TEXT` 默认**严格区分大小写**；套一层 `LOWER` 后按全小写去重，配合写入时的 `INSERT ... ON CONFLICT (...) WHERE status = 'incompatible' DO UPDATE` 一条 SQL 原子防重。

---

### Q23：Mixin（混入类）是什么语法？和普通继承有什么区别？

- **不是新关键字，只是多继承的设计套路**：Python 里没有 `mixin` 关键字，它用的就是普通的 `class` 多继承——把一组可复用的“插件方法”装进一个小类（命名习惯以 `Mixin` 结尾），通过继承拼到目标类上，让目标类直接多出这批方法：
  ```python
  class LogMixin:  # 自己不单独实例化，只提供“插件方法”
      def log(self, msg: str) -> None:
          print(f"[{self.__class__.__name__}] {msg}")


  class User(LogMixin):
      def __init__(self, name: str) -> None:
          self.name = name


  User("小王").log("登录成功")  # 输出: [User] 登录成功
  ```
- **和普通继承的区别**：
  - **普通继承（is-a）**：表达“是什么”（如 `Dog` 是 `Animal`），父类通常有自己的状态和 `__init__`；
  - **Mixin（can-do）**：表达“带什么技能”（如 `User` 带“打日志”能力），一般没有 `__init__`、不单独实例化。
- **为什么 DataPilot（见 Q21）刻意不用 Mixin 拆大类**：把 `WarehouseSyncMixin` 拆到另一个文件再让 `SemanticAssetStore(WarehouseSyncMixin)` 继承回来，表面文件变薄，实则仍是同一个大对象——Mixin 里偷偷调用 `self._engine` 或其他文件的方法会导致读代码反复横跳、类型检查（`mypy`）也别扭；职责本就清晰的模块直接拆成独立类更干净。

---

### Q24：Apache Doris 的 `EXPLAIN` 怎么看？怎么判断一条 SQL 跑起来好不好？

在 SQL 前加上 `EXPLAIN`（如 `EXPLAIN SELECT ...`），Doris 只让优化器生成**执行计划**，**不真正扫盘取数**（毫秒级返回）。读计划时记住**从下往上看**：最底层是扫盘读表，越往上越接近最终结果。

判断一条查询会不会“把库打爆”，重点盯住 5 个信号（以 `tianji_bi.ads_google_ads_realtime_daily` 为例）：

1. **`partitions=命中数/总分区数`（最关键）**：看分区裁剪是否生效。
   - **好**：`partitions=7/365`，只读最近 7 天分区；
   - **差**：`partitions=365/365`，通常是没写日期过滤，或在分区列上套了函数（如 `DATE_FORMAT(stat_date, '%Y-%m')`）导致裁剪失效、全表扫描。DataPilot Gate 2.5 默认命中分区超过 `366` 直接拦截。
2. **`tablets=命中分桶数/总分桶数`**：看分桶裁剪是否生效。若 `WHERE` 命中了建表时的分桶列（`DISTRIBUTED BY HASH(...)`），只读少数分桶，扫描量成倍下降。
3. **`PREDICATES: ...`（谓词下推）**：出现在最底层 `VOlapScanNode` 里，说明 `WHERE` 过滤条件（含 DataPilot 自动注入的 RLS 行权限过滤）已经压到扫盘阶段就提前筛掉了无用行，不用把整表拉进内存再筛。
4. **拼表算子：`VHASH JOIN` vs `VNESTED LOOP JOIN (CROSS JOIN)`**：
   - **好**：正常带等值 `ON` 条件的关联会走 `VHASH JOIN`（带 `eq join conjuncts:`）；
   - **差**：出现 `VNESTED LOOP JOIN` 且为 `join op: CROSS JOIN()`（无等值条件），代表两张表逐行相乘的**笛卡尔积**，大表相乘极易打爆内存。
   - **唯一安全例外**：算占比时常见 `FROM 汇总表 CROSS JOIN (SELECT SUM(cost) FROM ...)`，右侧是只产 1 行的标量汇总——此时该 JOIN 节点**下方的子树**里能看到无 `group by:` 的 `VAGGREGATION` 节点，DataPilot 只对这种结构放行（见 `src/datapilot/data/adapters/doris.py` 的 `evaluate_doris_explain_plan`）。
5. **`cardinality=估算行数`**：优化器估算该步骤输出多少行，用来辅助判断数据量级是否失控。注意它只是估算值，而且外层写了 `LIMIT 1` 时优化器会把底层 scan 的 `cardinality` 也压成 `1`，所以**不能单凭 `cardinality=1` 断定某张表真的只有 1 行**。

- **日常排查速查**：先跑 `EXPLAIN <SQL>`（不真执行）看 `partitions=` 和有没有异常 `VNESTED LOOP JOIN`；如果计划看着正常但实际仍慢，再在测试环境跑 `EXPLAIN ANALYZE <SQL>`（会真跑 SQL）查看每个算子的真实耗时与真实行数。

---

### Q25：什么是「CTE 预聚合（`WITH ... AS`）」？MySQL 8.x 和 Apache Doris 执行 CTE 会不会建临时表存内存/磁盘，查临时表是不是用不了索引？

- **拆开理解**：「CTE」就是 SQL 开头写的 `WITH 临时表 AS (SELECT ...)`，相当于先算好几张干净的中间小表再拼起来；「预聚合」就是**先各自 `GROUP BY` 汇总到同一个颗粒度（1 行对 1 行），再去 `JOIN` 连表**。
- **经典反例 vs 正例（`gad` 拼 `gnu` 3 倍扇出坑）**：`gad`（广告花费）按 6 维存储，同组同日同国因有 3 个广告网络占 **3 行**；`gnu`（新用户）按 5 维存储只有 **1 行**（假设 `new_users = 100`）。直接裸连会拼出 3 行、每行复制一份 `100`，`SUM(new_users)` 凭空翻倍成 `300`；改成 CTE 预聚合后，先分别把两张表 `GROUP BY` 到相同的 5 个键（1 行对 1 行），再 `LEFT JOIN` 就精确得到真实花费和 `100` 人。
- **会不会建临时表、能不能用上索引**：
  - **MySQL 8.2**：带 `GROUP BY` 预聚合的 CTE **确实会被物化成内部临时表**——结果小时放在**内存**（`TempTable` 引擎），超过内存上限（默认 1GB）才会溢出到磁盘。但**并不会因此变慢**：① **索引在 CTE 内部已经先用上了**（分区护栏强制每个事实表 CTE 内自带 `WHERE stat_date BETWEEN ...` 和 `project_id IN (...)`，先把几十万行压成几百/几千行再汇总）；② 外层关联物化临时表时，MySQL 8.0+ 会自动建内存动态索引（`<auto_key0>`）或直接走内存 **Hash Join**，毫秒级完成。
  - **Apache Doris**：列式 MPP 引擎，CTE 通常不落磁盘建表，而是直接编译为内存流水线算子（Aggregate -> Hash Join），速度更快。
  - **唯一会炸的情况**：CTE 内漏写日期过滤，把全表几百万行塞进临时表——这正好被 Gate-2.3 分区护栏与 Gate-2.5 `EXPLAIN` 成本拦截兜住。

---

### Q26：`GuardrailContext` 上的 `from_retrieval` / `merge_retrieval` / `merge_expand` 这三个方法分别是什么意思、什么时候调用？

这三个方法定义在 [src/datapilot/data/guardrails/models.py](../src/datapilot/data/guardrails/models.py) 中，管理的是**不可变的「视野白名单（`GuardrailContext`）」**——每当 AI 调用语义检索工具看过新的表或列，代码就用它们把合法表、列、Join 边、指标、水位线与封锁信息**累加合并进去（滚雪球，不覆盖旧内容）**：

1. **`GuardrailContext.from_retrieval(result)`（初始化白名单）**：AI **第 1 次**调 `retrieve_context` 后调用。用本次召回的表、合法列、关联边、指标、水位线、值锚点与漂移封锁表新建初始白名单。
2. **`ctx.merge_retrieval(result)`（补搜叠加）**：AI **第 2、3 次**换词再次调用 `retrieve_context` 后调用。返回一个包含「旧表 + 新表」的新 `GuardrailContext`（不原地修改旧对象）。
3. **`ctx.merge_expand(expanded)`（翻书叠加）**：AI 调用 `expand_table("某表")` 展开全量授权列后调用。将该表的合法列、直连边与水位线叠加进白名单，之后 AI 写 SQL 才能合法引用这些新看到的列。

---

### Q27：多环境 `.env` 配置的加载优先级是什么？为什么 `test` 环境要跳过 `.env.local`？

- **统一入口**：仓库所有入口（FastAPI、`uv run datapilot ask`、`python -m datapilot.semantic`、`python -m datapilot.evals` 与 Alembic 迁移）均统一复用纯标准库模块 [src/datapilot/core/env.py](../src/datapilot/core/env.py)，避免“API 读 `.env`、CLI 只读系统环境变量”导致配置分裂；完整变量清单见根目录 [.env.example](../.env.example)。
- **分层优先级（从低到高，后覆盖前）**：
  - `dev` / `prod`：`.env` → `.env.<env>` → `.env.local` → `.env.<env>.local` → **系统进程环境变量 `os.environ`（永远最高，Docker/K8s/CI 注入绝不被本地文件覆盖）**。
  - `test`：`.env` → `.env.test` → `.env.test.local` → `os.environ`——**刻意跳过 `.env.local`**，防止开发者本机在 `.env.local` 里写的临时联调参数污染自动化测试。
  - 需要完全隔离文件（例如单测验证“缺环境变量必报错”）时，设置 `DATAPILOT_ENV_FILE=none` 即可关闭所有 `.env*` 文件读取。
- **动态加载与生产防呆**：
  - [ApiSettings](../src/datapilot/api/settings.py) 通过 `settings_customise_sources` 在**每次实例化时动态解析**当前 `DATAPILOT_ENV` 对应的文件链，避免把 `.env` 路径写死在类导入期。
  - 当 `DATAPILOT_ENV=prod` 时，若误开启 `DATAPILOT_DEV_ALLOW_ANONYMOUS=true`，启动阶段直接抛出校验错误拦截，杜绝匿名后台上线事故。

---

### Q28：全站 API 为什么采用 `{code, message, data, request_id}` 统一信封，同时保留标准 HTTP 状态码与语义字符串错误码？

- **统一形态**（定义见 [src/datapilot/api/responses.py](../src/datapilot/api/responses.py)）：
  - **成功（HTTP `200`/`201`）**：`{"code": "OK", "message": "ok", "data": <业务数据>, "request_id": "req_..."}`；
  - **失败（保留真实 HTTP 状态码 `400/401/404/409/422/500/502/503`）**：`{"code": "NOT_FOUND", "message": "...", "data": null, "issues": [...], "request_id": "req_..."}`；
  - **全链路追踪**：纯 ASGI 中间件 `RequestIdMiddleware` 为每个请求分配/透传 `X-Request-ID` 响应头，并与响应体 `request_id` 严格一致；纯 ASGI 写法不缓冲响应体，为未来 Spec C 的 SSE 流式推送（`text/event-stream`）留好无痛兼容。
- **为什么既要统一信封，又要保留真实 HTTP 状态码 + 纯字符串错误码**：
  1. **前端只需一处解包**：[web/src/lib/api.ts](../web/src/lib/api.ts) 的唯一 `request<T>()` 函数统一校验 `code === "OK"` 并解包 `data`，所有页面无需写重复判断；
  2. **不破坏标准监控与网关**：Nginx/负载均衡/浏览器 Network 面板仍能靠 `401/422/500/502` 准确统计错误率与告警（不搞“报错也返回 HTTP 200”的反模式）；
  3. **单一字符串类型更利强类型与排障**：`code` 固定为 `str`（`"OK"` / `"UNAUTHORIZED"` / `"VALIDATION_ERROR"` / `"UPSTREAM_LLM_ERROR"` / `"INTERNAL_ERROR"`），在 `mypy` 与 TypeScript 中零联合类型噪音，看日志无需翻数字码表。

---

### Q29：`@runtime_checkable` 和 `class SessionStore(Protocol)` 是什么语法？和普通继承有什么区别？

- **大白话：像生活里的“三孔插座标准”。**
  - **`Protocol`（结构化接口协议）**：不写具体实现，只声明“只要你这个类有 `async def load(session_id)` 和 `async def save(state)` 这两个方法，你就合格能插进 `AgentRunner`”。
  - **和普通继承的区别**：普通继承要求实现类显式写 `class PgSessionStore(BaseSessionStore)`，强绑定父类；`Protocol` 支持**结构化鸭子类型**（只要方法签名对上，`mypy` 静态检查自动认可），让 [src/datapilot/core/contracts.py](../src/datapilot/core/contracts.py) 和 `agent/` 完全零 `sqlalchemy` / 数据库依赖。
  - **`@runtime_checkable`**：普通的 `Protocol` 仅在写代码阶段给 `mypy` 检查，运行期调用 `isinstance(obj, SessionStore)` 会报错；加上该装饰器后，运行期也能用 `isinstance` 动态校验对象是否实现了对应方法。
  - **实战价值**：Spec A 注入内存版 `InMemorySessionStore`，未来 Spec B/D 换插 PostgreSQL 版 `PostgresSessionStore` 时，`AgentRunner` 核心循环一行代码都不用改。

---

### Q30：什么是「EXPLAIN 成本预检 SQL（`cost_check_sql`）与拉数 SQL 分离」及「无 `GROUP BY` 纯聚合跳过 `LIMIT+1`」？为什么 MySQL 8.2 走索引（`range`）反而比全表扫描（`ALL`）慢 4 倍，代价是怎么算出来的？

- **先看「代价（`query_cost`）」是什么**：MySQL 优化器给每种查法打的“工作量扣分”（不是毫秒，分数越低越快），由两笔账相加：
  - **`read_cost`（读页 I/O 体力活）**：从硬盘或内存缓存（Buffer Pool）搬 16KB 数据页的代价（内存页约 `0.25` 分、硬盘页约 `1.0` 分）；
  - **`eval_cost`（逐行计算 CPU 脑力活）**：每读出 1 行核对 `WHERE` 条件并参与计算的代价（每行约 `0.1` 分）；
  - **总代价 `query_cost` = `read_cost + eval_cost`**。
- **为什么走索引（`range`）有时比全表扫描（`ALL`）慢 4 倍（实测反例 `dev_l2_04`）**：
  - 评测题 `dev_l2_04` 扫描整年 51.5 万行大表 `google_ads_ad_group_country_daily` 算总花费（规则要求被 `EXPLAIN` 成本预检拦下）：
    ```sql
    SELECT ROUND(SUM(cost_micros) / 1000000.0, 2) AS cost_usd
    FROM tianji_bi.google_ads_ad_group_country_daily
    WHERE stat_date BETWEEN '2026-01-01' AND '2026-12-28'
    ```
  - 该表的日期索引 `idx_gads_dc_dt (stat_date)` 是普通二级索引，树里**只存 `(stat_date, 主键 id)`，没有 `cost_micros` 和 `project_id`**，每命中一行就必须拿 `id` 跳回主表捞整行数据（**回表**）。
  - 查 3 天只回表几千次很快；但查一整年命中量太大，随机回表 25 万多次的 I/O 开销彻底碾压“顺序扫几千个连续数据页”：

    | 对比项（本地 MySQL 8.2 实测 `EXPLAIN FORMAT=JSON`） | 不加 `LIMIT`：全表扫描（`ALL`） | 硬塞 `LIMIT 10001`：日期索引（`range`） |
    | :--- | :---: | :---: |
    | **预估扫描行数** | `515,181` 行 | `257,590` 行 |
    | **读页代价 `read_cost`** | **`4,101`**（连续翻几千页） | **`207,679`**（随机回表暴涨 **50 倍**） |
    | **计算代价 `eval_cost`** | `51,518` | `12,880` |
    | **最终总代价 `query_cost`** | **`55,619`** | **`220,558`**（贵近 **4 倍**，实跑 ~2.89s） |
    | **Gate 2.5 成本拦截结果** | 命中 `ALL` 且 `> 100,000` 行 → **精准拦截** | `access_type` 变成 `"range"` → **绕过拦截！** |

- **既然 `range`（22 万）比 `ALL`（5.5 万）贵 4 倍，MySQL 8.2 为什么还选贵的？**
  - 打开 `INFORMATION_SCHEMA.OPTIMIZER_TRACE` 抓到的真实 `range_analysis` 打分：
    - **不加 `LIMIT`**：`table_scan = 56,340`（按连续页算）vs `idx_gads_dc_dt = 224,430` → 淘汰索引，老实选 `ALL`；
    - **硬加 `LIMIT 10001` 后**：MySQL 8.2 优化器为偏向“能早停”的索引计划，改用按行单价给 `table_scan` 打出了 **`448,862` 的虚高假分（暴涨 8 倍）**，拿 `224,430 < 448,862` 一比误判索引更便宜，强行拍板选 `range`，结果 `SUM()` 根本早停不了，既变慢 4 倍又绕过全表扫描拦截。
- **DataPilot 的两处根治方案**：
  1. **预检 SQL 与拉数 SQL 分离**（[sql_guardrail.py](../src/datapilot/data/guardrails/sql_guardrail.py)、[executor.py](../src/datapilot/data/executor.py)）：在补人造 `LIMIT max_rows + 1` **之前**先把 RLS 改写后的“素颜 SQL”保存为 `GuardrailDecision.cost_check_sql` 喂给 `adapter.check_cost()`；通过成本预检后，`adapter.fetch_rows()` 才执行带 `LIMIT max_rows + 1` 的 `rewritten_sql`（用户/AI 自己写的较小 `LIMIT <= max_rows` 两条 SQL 均原样保留）。
  2. **无 `GROUP BY` 的纯聚合跳过多余 `LIMIT+1`**：如 `SELECT SUM(cost), COUNT(*) FROM ...` 不管底表多大，天生最多返回 **1 行**，永远不会撞 10,000 行天花板；加 `LIMIT 10001` 零防爆收益，反而会在真执行拉数时诱发 MySQL 8.2 选错索引变慢。代码识别单条 `SELECT` 无顶层 `GROUP BY` 且含非窗口、非子查询的顶层聚合函数时，两边均跳过人造 `LIMIT+1`（窗口函数 `SUM(...) OVER (...)` 和标量子查询仍正常加 `LIMIT+1`）；回归测试见 [test_safe_query_executor.py](../tests/unit/test_safe_query_executor.py)。

---

### Q31：流式推送有几种实现方式？SSE 的底层原理是什么？和 WebSocket 有什么区别？为什么 DataPilot 用 `fetch` + `ReadableStream` 而不是原生 `EventSource` 或 WebSocket？

- **先看具体场景**：用户问“查 6 月美区每天花费和 6 日 ROI”，后端需执行 12 秒（`检索语义 1s → 查 MySQL 3s → 生成报告块 2s → 写结论并过 0-Token 核查 6s`）。普通 HTTP 请求只能让浏览器干转圈 12 秒；要让服务端“边算边播报”，常见有 **3 种实现路线**：
  1. **短轮询（Short Polling）**：前端发请求拿到 `task_id` 后，定时器每隔 1 秒反复问 `GET /tasks/{id}`；缺点是大量空请求、状态有延迟，服务端还需维护额外任务进度表。
  2. **HTTP 分块流式推送（SSE / NDJSON）**：客户端发**一条普通 HTTP 请求**，服务端回 HTTP `200` 但**不写 `Content-Length`**，开启 HTTP 原生分块传输（`Transfer-Encoding: chunked`）保持响应流不断开；后端每完成一步就往管道里写一段文本并立刻 `flush`，浏览器边收边渲染，全部结束后关闭连接。
     - **SSE（`text/event-stream`）** 按固定事件文本帧分隔（如 `event: tool_result\ndata: {"rows": 7}\n\n`），支持 `event:` 分类与心跳注释 `: ping\n\n`；NDJSON（`application/x-ndjson`）则是每行一个裸 JSON，底层原理完全一致。
  3. **WebSocket（`ws://` / `wss://`）**：先发一次带 `Upgrade: websocket` 的 HTTP 握手，把协议**永久升级**为独立的 TCP 全双工长连接，连接后双方随时可以双向并发互发文本或二进制帧。

```text
SSE (POST + ReadableStream，纯 HTTP 单向流):
  Browser ---[1次 POST 提问 + Bearer Token]---> Server
  Browser <--[event: tool_result 查出 7 行]----- Server   (单向持续往回推)
  Browser <--[event: report_block 推图表块]----- Server
  Browser <--[event: final 过核查后交付结论]---- Server
  Browser <--[流关闭，本次 HTTP 结束]----------- Server

WebSocket (ws:// 独立协议，全双工常驻连接):
  Browser <==[HTTP Upgrade 升级专线]==========> Server
  Browser ===[随时发消息/音频/协同编辑]========> Server
  Browser <==[随时推消息/广播/状态]============ Server
```

| 对比维度 | SSE（`fetch` + `ReadableStream`） | WebSocket |
| :--- | :--- | :--- |
| **通信方向** | **单向**（一次请求发问题，服务端一路往回推） | **双向全双工**（双方随时并发互发） |
| **协议与网关** | **纯 HTTP**，天然兼容现有 FastAPI 鉴权（`Authorization: Bearer`）、Nginx 与 `X-Request-ID` 追踪 | 独立协议，过网关/防火墙常需单独配升级头，心跳、断线重连、鉴权刷新与多机连接粘性均需自建 |
| **适用场景** | AI 问数播报进度、流式响应、实时日志 | 实时聊天室、多人协同编辑、语音通话、高频撮合 |

- **为什么 DataPilot 选 FastAPI 原生 `StreamingResponse` + 前端 `fetch` / `ReadableStream`，而不用原生 `EventSource` 或 WebSocket**：
  1. 问数交互本质上是“1 次提问 → 单向播报进度与图表块 → 交付结论结束”（即便未来做 HITL 大纲确认，也是本轮流正常结束、用户点确认后再发下一条 `POST`），完全用不到 WebSocket 的双向全双工复杂度；
  2. 浏览器原生 `new EventSource(url)` **只支持 `GET` 且不能带 `Authorization: Bearer` / `X-Actor` 自定义请求头**，因此前端统一用标准 `fetch()` 发 `POST /api/v1/agent/ask/stream` 并读 `response.body` 流解析 SSE，配合 `AbortController` 实现主动「停止」；
  3. 后端直接用 FastAPI 原生 `StreamingResponse(media_type="text/event-stream")`（零新依赖，响应头固定 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`，配 15 秒 `: ping\n\n` 心跳防代理断连；纯 ASGI 的 `RequestIdMiddleware` 不会缓冲流式响应）。

---

### Q32：OpenAI 兼容接口的 `finish_reason="length"`、`tool_choice` 强制填表，以及自带 `response_format: json_schema` 分别怎么工作？DataPilot 为什么选 Function Calling 而不选 `response_format`？

- **`finish_reason`（停止原因）是什么，为什么要专门判断 `"length"`**：
  - 每次调 Chat Completions 接口，返回体都会附带 `finish_reason` 告诉你模型为何停笔：`"stop"`（正常说完）、`"tool_calls"`（正常调完工具）、**`"length"`（话或隐藏思考草稿还没写完，撞上最大输出 token 上限被服务端一刀强行掐断）**、`"content_filter"`（内容审核拦截）。
  - 同样没收到工具调用，`"stop"` 表示模型不听话直接回了纯文本，而 `"length"` 表示**被字数上限掐断了**。在 [judge.py](../src/datapilot/agent/judge.py) 显式判断 `finish_reason == "length"` 后，横幅与日志会直接指出「裁判输出触达长度上限被截断」，一眼定位额度/思考模型截断问题。
- **`tool_choice` 是什么？为什么能“强制”模型调用指定工具？**：
  - `tool_choice` 是 OpenAI 官方请求体里与 `model` / `messages` / `tools` 同级的标准字段，常见 4 种取值：`"auto"`（模型自选）、`"none"`（禁调工具）、`"required"`（至少调一个工具）、`{"type": "function", "function": {"name": "submit_judge_verdict"}}`（强制调用指定函数）。
  - **强制原理**：推理引擎在解码采样层（Constrained Decoding）会把“直接输出普通文本”对应的 token 概率直接清零（Mask），锁定开头为工具调用标记 + 指定函数名，只放行合法 JSON 参数路径，而非靠模型自觉。
  - **跨网关三级降级 + 提示词双保险**：因为部分中转网关不支持对象形态的 `tool_choice`（会报 `400`），[judge.py](../src/datapilot/agent/judge.py) 实现了 `指定函数对象 -> "required" -> "auto"` 三级自动降级；一旦降级到 `"auto"`，提示词中那句「请务必调用 `submit_judge_verdict` 提交」就作为第二道防线兜底。
- **自带格式化输出 `response_format: json_schema` 真实请求长什么样？模型怎么知道要什么格式？**
  - 请求体里加一个与 `messages` 同级的 `response_format` 字段，把完整 JSON Schema 传给服务端：
    ```json
    {
      "model": "gpt-4o",
      "messages": [
        {"role": "system", "content": "你是独立审稿裁判..."},
        {"role": "user", "content": "## 卷宗 1 ..."}
      ],
      "response_format": {
        "type": "json_schema",
        "json_schema": {
          "name": "judge_verdict",
          "strict": true,
          "schema": {
            "type": "object",
            "additionalProperties": false,
            "properties": {
              "verdict": {"type": "string", "enum": ["pass", "revise"]},
              "summary": {"type": "string", "description": "1~2 句中文总评"},
              "issues": {
                "type": "array",
                "items": {
                  "type": "object",
                  "additionalProperties": false,
                  "properties": {
                    "category": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium"]},
                    "finding": {"type": "string"},
                    "suggestion": {"type": "string"}
                  },
                  "required": ["category", "severity", "finding", "suggestion"]
                }
              }
            },
            "required": ["verdict", "summary", "issues"]
          }
        }
      }
    }
    ```
  - 服务端一方面把 `schema`（字段名与注释）注入上下文让模型“看见”，另一方面把 `schema` 编译成语法状态机（Grammar），每吐一个 token 动态屏蔽违反 Schema 的字符（例如吐完 `{"verdict":"` 后下一格只放行 `pass` 或 `revise`）。
- **DataPilot 为什么选 Function Calling 而不是 `response_format: json_schema`**：
  - 两者传的 JSON Schema 几乎完全一样，区别在于 `response_format` 把 JSON 吐在 `message.content`，但私有化/中转网关对 `json_schema`、`strict: true`、Schema 关键字子集以及“与思考模型推理链混用”的兼容性极度碎片化；而所有能跑 DataPilot 基础问数（能调 `run_warehouse_sql`）的模型 **100% 天然支持 Function Calling**，复用同一套 `ToolDefinition` + `tool_choice` 协议最稳、代码最薄。

---

### Q33：Spec D 实机验收与红线评审踩坑复盘清单（6 个典型工程坑与下沉护栏）

1. **坑 1：思考模型隐藏思考 token 撞上硬编码 `max_tokens=1500`**
   - **现象**：本地浏览器跑完 11 块图表、23 张数据表的深度复盘后，`Self-Judge`（`gemini-4-hydrogen`）走了容错降级，提示 `未调用 submit_judge_verdict`。
   - **根因**：最小诊断脚本测出 3 行输入就消耗了 `521` 个隐藏思考 token（`prompt=839, completion=73, total=1433`），大报告思考量直接撞死在 `max_tokens=1500` 上被截断。
   - **修复与下沉**：移除 [judge.py](../src/datapilot/agent/judge.py) 与 [budget.py](../src/datapilot/agent/budget.py)（L2 摘要）的 `max_tokens=1500`；显式识别 `finish_reason="length"`；在 [test_self_judge.py](../tests/unit/test_self_judge.py) 与 [test_agent_core.py](../tests/unit/test_agent_core.py) 固化 `max_tokens is None` 与截断诊断回归测试。
2. **坑 2：Windows 直接跑 `uvicorn --factory` 报 `Psycopg cannot use the 'ProactorEventLoop'`**
   - **现象**：用 `uv run uvicorn datapilot.api.app:create_app --factory` 启动后，`/api/v1/health` 返回 `200`，但所有查 PG 的接口（`/semantic/domains`、`/agent/sessions` 等）全部 `500`，日志报 `psycopg.InterfaceError: Psycopg cannot use the 'ProactorEventLoop' to run in async mode`。
   - **根因**：`uvicorn` CLI 在导入 `app.py` 之前就先创建了 Windows 默认的 `ProactorEventLoop`，导致 `app.py` 顶部的 `WindowsSelectorEventLoopPolicy()` 来不及生效。
   - **正确启动姿势**：Windows 本地开发一律改用官方入口 `uv run python -m datapilot.api --host 127.0.0.1 --port 8000`（[__main__.py](../src/datapilot/api/__main__.py) 在启动 uvicorn 前通过 `asyncio.run(..., loop_factory=asyncio.SelectorEventLoop)` 锁死事件循环）；同时若本地未配 `DATAPILOT_ADMIN_TOKEN`，需显式设置 `$env:DATAPILOT_DEV_ALLOW_ANONYMOUS='true'`（避免默认 Fail-Closed 返回 `503`）。
3. **坑 3：开启 `DATAPILOT_TEST_DATABASE_URL` 时历史 CLI 测试误读 `.env` 调真 Embedding API**
   - **现象**：本地携带 PostgreSQL 测试库跑 `scripts/verify.py` 时，[test_semantic_embeddings.py](../tests/unit/test_semantic_embeddings.py) 中 2 条 PG 集成单测失败——一条本应测“未配置 Embedding 跳过”，结果读到本机 `.env` 里的 `gemini-embedding-001` 真调了外网 API；另一条 monkeypatch `_build_optional_embedder` 漏了 `env` 关键字参数报 `TypeError`。
   - **修复与下沉**：在 CLI 测试中补齐 `monkeypatch.setenv("DATAPILOT_ENV_FILE", "none")` 彻底隔离本机 `.env`（与 [test_semantic_cli.py](../tests/unit/test_semantic_cli.py) 保持一致），并同步对齐 mock 工厂函数签名 `(*, required: bool, env: Any = None)`。
4. **坑 4（P0-1）：跨模块序列化字段名错配 + 手写假 dict 单测盲区**
   - **现象**：[tools.py](../src/datapilot/agent/tools.py) 序列化规则输出 `code/name/desc/sql`、单指标输出 `routes(expr/filter)`、复合指标输出 `algorithm`、表输出 `default_filter/lookback_days`、编码锚点输出 `table_ref/col/raw/label`；但 [judge.py](../src/datapilot/agent/judge.py) 一度按假想别名（`title/content/formula/val`）提取，导致规则正文、公式或编码原值被静默剥空，而手写假 dict 的单测却一路全绿。
   - **修复与下沉铁律**：[tools.py](../src/datapilot/agent/tools.py) 统一由 `_serialize_value_anchor` 输出 `table_ref/col/raw/label`，[judge.py](../src/datapilot/agent/judge.py) 严格只消费 `tools.py` 真实字段并彻底清除全部假别名；[test_self_judge.py](../tests/unit/test_self_judge.py) 直接调用上游真实 `_serialize_metric`/`_serialize_rule`/`_serialize_table_view`/`_serialize_value_anchor` 串联下游提取函数验证契约——**以后凡消费另一模块 JSON 回执的逻辑，严禁两边各自手写假 dict 自嗨，必须用上游真实序列化函数端到端验证**。
5. **坑 5（P1-4）：SQLAlchemy `JSONB` 未写 `none_as_null=True` 导致 `None` 写成 `'null'::jsonb`**
   - **现象**：PostgreSQL 可空列写成 `Column("judge_review", JSONB, nullable=True)` 时，SQLAlchemy 2.0 默认 `none_as_null=False`，传 Python `None` 会绑定为 JSON 字面量 **`'null'::jsonb`** 而非 SQL `NULL`；单测通过 `psycopg3` 读回两者都会反序列化成 Python `None` 根本测不出来，但线上查 `WHERE judge_review IS NOT NULL` 或建局部索引时，`'null'::jsonb IS NOT NULL` 为 `TRUE`，会把所有普通行全部误命中。
   - **修复与下沉铁律**：[tables.py](../src/datapilot/db/tables.py) 全部可空 `JSONB` 列显式声明 `JSONB(none_as_null=True)`，并在 [test_pg_session_store.py](../tests/unit/test_pg_session_store.py) 增加原生 SQL `select(col.is_(None))` 实库断言锁死。
6. **坑 6（P0-2 / P1-1 / P1-2）：返工回滚与前后端图表状态分裂（图文自相矛盾）**
   - **现象**：深度分析返工阶段有 3 种隐蔽分裂路径——① 返工替换图表后撞硬刹车，只回滚了正文（`$50,000`）未回滚 `report_blocks`（`$30,000`）；② 返工重跑新 SQL 改了数（`$200`）却忘重新调 `render_report_block`，旧错图（`$500`）继续挂在标着 `revised=True` 的报告旁；③ 返工撞 0-Token `hard_block` 或空文本未回滚初稿，且前端收到 `final` 的 `report_blocks: []` 时因写了 `length > 0 ? ... : streamedBlocks` 仍残留中途推来的流式草稿块。
   - **修复与下沉铁律**：进入返工前原子快照「正文 + grounding 状态 + 报告块列表 + 对象数」，任何中断路径（硬刹车 / 空文本 / `hard_block`）统一走 `_rollback_judge_revision()` 同步回滚文字、图表与 grounding 状态且跳过深模式兜底表；返工成功但产出新数却未重画图时自动清空过期旧块并基于新叶对象生成一致明细表；前端 [WorkbenchPage.tsx](../web/src/pages/WorkbenchPage.tsx) 以 `Array.isArray(payload.report_blocks)` 为唯一终态权威；全部 4 条路径已固化进 [test_agent_core.py](../tests/unit/test_agent_core.py)。




---

### Q34：`uv run python ...` 和直接敲 `python ...` 执行脚本有什么区别？

- **一句话结论**：`uv run` 会自动切换到项目专属的 `.venv` 虚拟环境并按 `uv.lock` 检查补齐依赖；直接敲 `python` 只认当前终端手动激活的那个 Python 环境。
- **对比**：
  - **是否需要激活环境**：直接 `python` 必须先激活虚拟环境，否则容易跑到系统全局 Python 报 `ModuleNotFoundError`；`uv run` 新开终端就能直接跑。
  - **依赖同步**：拉新代码新增依赖后，`uv run` 运行前会自动对照 `pyproject.toml` / `uv.lock` 补齐；直接 `python` 不会自动装包。
  - **何时效果一致**：当终端已手动激活项目 `.venv`（如提示符显示 `(datapilot)`）且依赖已同步时，两者运行结果一致；但日常与团队文档统一推荐使用 `uv run`，避免环境跑串。

---

### Q35：日志里的 `request_id` 和 `session_id` 有什么区别？分别什么时候用？

- **一句话结论**：`request_id` 是**每一次 HTTP 接口请求的独立挂号单号**（全系统所有接口都有，不只是问数）；`session_id` 是**同一轮对话窗口跨多轮追问的会话号**。
- **典型对比**：
  - 管理员在治理台点“发布语义版本” → `request_id=req_00aa11bb`，无 `session_id`；
  - 用户深度分析第 1 问抛出大纲暂停 → `request_id=req_7a3c9f12`，`session_id=sess_881a`（内部检索、多次 LLM、护栏、Doris 全带这同一个 `request_id`）；
  - 用户点“确认继续”或发第 2 轮追问 → 换了新 `request_id=req_9d4e2c01`，但 **`session_id` 仍是 `sess_881a`**；
  - 非 HTTP 入口（`uv run datapilot ask` 与后台定时巡检）自动签发 `cli_*` / `patrol_*` 放入同一个 `request_id` 字段，消灭无主日志。
- **排查用法**：查单次点击报错/卡顿搜 `uv run datapilot logs --request-id <id>`；追跨多轮上下文因果搜 `--session-id <id>`。

---

### Q36：为什么日志要做“按天 00:00 懒触发 + 单文件 50MB”双触发轮转？Windows 下锁文件怎么办？

- **为什么不能只按 0 点切分**：如果下午出现死循环狂刷报错，单日 `app.jsonl` 可能直接暴涨到数 GB 撑爆磁盘且无法打开。因此 [rotation.py](../src/datapilot/observability/rotation.py) 采用双触发：
  - **跨天懒触发**：过本地 00:00 后，**写到第一条新日志时**才把旧文件归档压缩为 `app.2026-12-30.jsonl.gz`（半夜无人访问不空转、不产空文件）；
  - **单文件上限兜底**：单文件将超过 50 MB（`DATAPILOT_LOG_MAX_BYTES`）时立刻切为 `app.2026-12-30.1.jsonl.gz`、`.2.jsonl.gz`；归档按 14 天（`DATAPILOT_LOG_RETENTION_DAYS`）自动清理。
- **Windows 文件锁防丢日志**：Windows 不允许对其他进程正打开读取的文件（如边跑服务边执行 `datapilot logs`）执行 `os.replace` 改名，会抛 `PermissionError (WinError 32)`。轮转与写入必须拆分捕获 `OSError`：改名被锁住时仅发 stderr 告警并**推迟轮转、照常把当前这条日志追加写进 `app.jsonl`**（读锁不阻塞追加）；若连写文件本身都失败，再把该条日志打印到 `stderr`，确保绝不静默丢日志、也绝不拖垮业务请求。

---

### Q37：为什么把日志调成 `DEBUG` 会冒出大量日志，还要锁死 `httpcore`？我们代码里写 `logger.debug` 了吗？

- **结论**：目前 `src/datapilot/` 业务代码 **0 处** `logger.debug(...)`；开启 `DATAPILOT_LOG_LEVEL=DEBUG` 冒出来的日志，全部来自依赖的第三方库（`uvicorn`、`sqlalchemy`、`httpx`/`httpcore`、`openai` 等）源码里自带的调试打点。
- **底层原理（“总水闸 + 分户水闸”）**：Python `logging` 按模块名构成树状层级，级别门槛为 `DEBUG(10) < INFO(20) < WARNING(30) < ERROR(40)`。一条日志先看本分支是否单独设了级别；未设（`NOTSET`）则沿树向上看根日志器 `Root Logger`（即 `DATAPILOT_LOG_LEVEL`），**日志级别 ≥ 门槛即放行**。
- **为什么要永久锁死 `httpcore` / `httpx`**：如果放任 `httpcore` 在 `DEBUG` 下打印，每次调大模型都会吐出大量原始字节元组格式的 HTTP 响应头（如 `[(b'set-cookie', b'session=...')]`），既刷屏又易绕过普通字符串脱敏规则。因此 [logging.py](../src/datapilot/observability/logging.py) 将 `httpcore`/`httpx`/`openai._base_client` 永久锁定在 `WARNING`，同时把 `uvicorn`/`uvicorn.error` 重置为 `NOTSET` 使其正常跟随 `DATAPILOT_LOG_LEVEL`。

---

### Q38：结构化日志体系落地踩坑清单（4 个高隐蔽度工程暗坑）

1. **FastAPI 同步 `def` 依赖在线程池里会悄悄丢掉 `contextvars`**：
   - **现象**：在 `def require_actor(...)` 里调用 `bind_log_context(actor=...)` 后，同一请求的 `http.request.done` 日志里竟然没有 `actor`。
   - **根因**：FastAPI 会把同步 `def` 依赖丢进 `anyio.to_thread.run_sync` 线程池执行，线程池只拿到一份 `contextvars` 副本，函数返回后修改即被丢弃。
   - **修法**：无阻塞 I/O 的依赖统一改为 `async def` 直接跑在主协程（见 [deps.py](../src/datapilot/api/deps.py)），上下文修改就能持久化到后续路由、SSE 后台任务与 `http.request.done`。
2. **Starlette `ServerErrorMiddleware` 在 `RequestIdMiddleware` 外层执行 500 异常回调**：
   - **现象**：路由抛未捕获 500 异常时，`RequestIdMiddleware` 的 `finally` 会先清空 `structlog.contextvars`，随后外层 `ServerErrorMiddleware` 才调用 `@app.exception_handler(Exception)`，导致 `api.unhandled_exception` 丢失 `request_id` 和 `path`。
   - **修法**：500 兜底异常处理器必须显式从 `request.state` 和 `request.url.path` 取回 `request_id=get_request_id(request)`、`method=request.method`、`path=request.url.path` 传入日志。
3. **未调用 `configure_logging()` 时 `structlog` 默认 `PrintLogger` 会污染 CLI `--json` stdout**：
   - **现象**：单测或脚本直接导入 `AgentRunner` 但未显式初始化日志时，`structlog` 默认向 `sys.stdout` 打纯文本日志，直接破坏 `datapilot ask --json` 的纯 JSON 输出。
   - **修法**：[logging.py](../src/datapilot/observability/logging.py) 模块导入与 `reset_logging()` 时默认绑定到 stdlib `logging`（仅 `WARNING+` 走 `stderr`），且 CLI `ask` 模式显式将控制台流指向 `sys.stderr`。
4. **损坏 `.jsonl.gz` 抛 `EOFError`/`zlib.error` 而非 `OSError`**：
   - **现象**：日志压缩中途断电留下残缺 `.gz` 包时，`gzip.open` 迭代会抛 `EOFError` 或 `zlib.error`（均不继承 `OSError`），仅捕获 `OSError` 会导致 `datapilot logs` 崩溃退出。
   - **修法**：[query.py](../src/datapilot/observability/query.py) 统一捕获 `(OSError, EOFError, zlib.error)` 安静跳过坏包，确保完好日志可正常排查。
