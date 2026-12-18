# Design

## Context

详见 `proposal.md` 的背景动机与 `specs/` 下的三份能力规格。当前仓库已具备 Python 3.12、`uv`、`ruff`、`mypy`（`disallow_untyped_defs = true`）、离线 `pytest`、多阶段 `Dockerfile` 以及 AST 架构边界检查（`tests/unit/test_architecture_boundaries.py`），但 `[project].dependencies` 为空，`src/datapilot/core/` 仅有空的 `__init__.py`。

同时，`docs/09-datapilot-testing-and-review-strategy.md` 将 `src/datapilot/core/security` 与 `pyproject.toml` 划为**必须人工逐行审查的红区**，单 PR 改动超过 400 行会触发拆单告警。因此 `core/` 的设计必须在保证强类型安全与零业务特化的前提下保持极高代码密度，避免过度拆分碎片文件。

## Goals / Non-Goals

**Goals:**
- 以紧凑的 4 个核心子模块（`errors.py`、`security.py`、`contracts.py`、`policy.py`）+ 包导出（`__init__.py`）交付全部全局契约，将红区 `security.py` 控制在 250 物理行以内、全包可执行语句控制在 350 条以内（`ruff format` 格式化物理总行数 ≤ 550 行）。
- 通过 `sys.stdlib_module_names` + 三项基础库白名单将 `core/` 的零框架反转依赖固化为自动化 AST 门禁。
- 让所有模型默认不可变（`frozen=True`）且严禁未声明扩展字段（`extra="forbid"`，仅环境变量 `CoreSettings` 设 `extra="ignore"` 以兼容宿主机其它环境变量）。

**Non-Goals:**
- 不引入 `sqlglot`、数仓连接器、PostgreSQL 连接池、DuckDB 或 OpenTelemetry SDK（分别归属后续 `data/`、`db/`、`observability/` 变更）。
- 不在 `CoreSettings` 中预先声明尚未开发的 PG DSN、模型 API Key 或 Doris 超时等推测性配置字段。
- 不在 `core/` 中硬编码任何垂直业务规则（如广告归因成熟期天数、特定币种或表名）。

## Decisions

### 1. 模块组织与导入白名单门禁
- **决策**：`src/datapilot/core/` 仅划分为 4 个高内聚文件：
  - `errors.py`：三档错误枚举 `FailureDisposition`、`DataPilotError` 基类与三个处置子类（`RetryableTransientError`、`RecoverableToolError`、`FailClosedError`）。
  - `security.py`：`CoreSettings`、`CredentialCipher`（`MultiFernet`）、`RowFilter`、`TableGrant`、`UserContext`（含 `rls_policy_hash`）。
  - `contracts.py`：`LogicalDataType`、`Additivity`、`ColumnMeta`、`DataObjectMeta`、`ChartType`、`ChartEncodings`、`ChartSpec` 及图表资格矩阵纯函数（`eligible_chart_types`、`validate_chart_eligibility`）。
  - `policy.py`：`HarnessPolicy` 及模块级常量 `FAST_POLICY`、`DEEP_POLICY`。
  - 同时升级 `tests/unit/test_architecture_boundaries.py`：对 `core/` 下的绝对与相对导入统一校验顶层包名，仅放行 `sys.stdlib_module_names | {"pydantic", "pydantic_settings", "cryptography"}` 及 `datapilot.core` 自身。
- **备选方案对比**：
  - *按每个类拆成 10+ 个小文件*：放弃，增加无谓的样板导入与跨文件跳转，加重人工逐行审查负担。
  - *继续沿用黑名单检查 `core/` 导入*：放弃，黑名单无法自动拦截未来新增的第三方库（如 `httpx`、`sqlglot`、`pyarrow`）意外渗入 `core/`。

### 2. `MultiFernet` 多密钥平滑轮换与最小 `CoreSettings`
- **决策**：`CoreSettings` 通过 `DATAPILOT_` 前缀读取 `app_env`（`dev`/`test`/`staging`/`prod`）与 `secret_keys: SecretStr`（逗号分隔的 URL-safe Base64 32 字节 Fernet 密钥列表）。`CredentialCipher` 在构造时将密钥列表解析为 `MultiFernet([Fernet(k) for k in keys])`：
  - `encrypt(plaintext: str) -> str` 始终用第一把主密钥生成 UTF-8 密文串；
  - `decrypt(token: str) -> str` 自动按序尝试所有已注册密钥，捕获 `InvalidToken` 后统一转化为不带任何密钥/密文细节的 `FailClosedError(code="CREDENTIAL_DECRYPT_FAILED")`；
  - 自定义 `__repr__` 仅输出密钥数量（如 `CredentialCipher(keys=2)`），彻底阻断日志与堆栈泄漏主密钥。
- **备选方案对比**：
  - *手写 `AES-256-GCM` nonce/tag 拼接与版本头解析*：放弃，`Fernet` 已内置 AES-128-CBC + HMAC-SHA256 认证加密与官方 `MultiFernet` 轮换原语，代码更短且零随机数误用风险。

### 3. 显式白名单 `UserContext` 与无 SQL 解析器的确定性 `rls_policy_hash`
- **决策**：
  - `TableGrant` 强制要求 `allowed_columns: frozenset[str]` 非空且不含 `"*"`（`pii_columns` 同理不含 `"*"`），表标识统一归一化为小写 `db.table` 键；未命中 `table_grants` 的表一律视为无权限（Fail-Closed）。
  - `RowFilter` 限定为结构化 `(column: str, op: Literal["eq", "in"], values: tuple[str | int | bool, ...])`（校验列名标识符格式合法、`eq` 恰好 1 个值、`in` 至少 1 个值且对 `in` 的取值做确定性去重排序）。
  - `UserContext.rls_policy_hash` 将归一化后的 `table_grants`（按表名排序 -> 排序后的 `allowed_columns` -> 排序后的 `pii_columns` -> 按 `(column, op, values)` 排序后的 `row_filters`）序列化为紧凑 canonical JSON 并计算 SHA-256 十六进制摘要。
- **备选方案对比**：
  - *允许行权限存储自由 SQL 字符串*：放弃，`core/` 不引入 `sqlglot` 就无法做语义等价归一化与语法防注入校验，结构化谓词可让下游 `data/guardrails/` 直接构造 AST 字面量节点，从根源消灭 RLS 注入。

### 4. `ChartSpec` 双重防 XSS 与后端单一事实源图表资格矩阵
- **决策**：
  - **双重防 XSS**：① `ChartSpec` 与 `ChartEncodings` 均开启 `ConfigDict(frozen=True, extra="forbid")`，封死透传原生 ECharts `option` 字典的旁路；② 对契约内所有非空字符串字段运行统一脚本特征检测（不区分大小写匹配 `function\s*\(`、`=>`、`javascript:`、`<\s*script\b`、`on\w+\s*=`），命中即抛校验错误。
  - **统一图表资格矩阵**：在 `contracts.py` 内依据 `DataObjectMeta` 映射列的 `LogicalDataType` 与 `Additivity` 判定合法 `ChartType`：
    - 校验所有 `encodings` 引用的列均在 `DataObjectMeta.columns` 中；
    - 当任意度量列为 `Additivity.NON_ADDITIVE`（如 ROAS、留存率）时，硬性排除 `PIE`、`STACKED_BAR`、`STACKED_AREA`（防比率强行求和算占比）；
    - 当任意度量列为 `Additivity.SEMI_ADDITIVE`（如期末在订会员数、DAU）且 `x` 轴不是 `LogicalDataType.TEMPORAL` 时，排除表达跨期累加构成的 `PIE`、`STACKED_BAR`、`STACKED_AREA`；
    - 其它图表按轴形态匹配（如 `DUAL_AXIS` 要求 `y` 与 `y2` 均非空数值列，`PIE` 要求 1 个分类维度 + 1 个全可加数值列，`SCATTER` 要求双数值轴，`LINE` 优先时间或有序轴等）。
    - `validate_chart_eligibility(spec, meta)` 若发现 `spec.chart_type` 不在合法清单中，抛出 `RecoverableToolError(code="INELIGIBLE_CHART_TYPE")` 并附带合法候选列表，便于 Agent 在单步内自动修正。
- **备选方案对比**：
  - *仅在前端 `web/` 维护图表切换规则*：放弃，会导致后端 `render_report_block` 放行了 AI 生成的错误饼图，前后端规则双写易漂移。

### 5. 不可变双模 `HarnessPolicy` 与强制数字溯源不变量
- **决策**：`HarnessPolicy` 将 `enforce_number_provenance` 类型直接收紧为 `Literal[True] = True`（在类型层与运行期同时锁死快慢双路径均不可绕过 0-Token 数字核对），5 类硬刹车阈值统一使用 `PositiveInt`。预置 `FAST_POLICY`（`max_steps=12`，关沙箱/大纲/裁判）与 `DEEP_POLICY`（`max_steps=25`，开沙箱/大纲/裁判）。

## Risks / Trade-offs

- **[Risk] 结构化 `RowFilter`（仅 `eq` / `in` 且同表按 `AND` 组合）暂不支持跨列 `OR` 的极少数特例行权限** → **Mitigation**：覆盖 95%+ 企业部门/国家/产品线隔离场景且保证 100% 零注入；未来若确有跨列 `OR` 需求，可在不破坏现有字段的前提下扩展 `RowFilterGroup` 联合类型。
- **[Risk] 脚本特征正则可能误伤极少数正文中恰好写有 `=>` 符号的图表备注（如 `"A => B"`）** → **Mitigation**：在文档与错误提示中明确箭头符号请使用 `->` 或 Unicode `→`，优先确保零 XSS 逃逸；单测同步覆盖正常中文标点、数学比较符与箭头文本边界。
- **[Risk] 引入 `cryptography` 与 `pydantic` 增加基础镜像体积** → **Mitigation**：两者均为 `manylinux` 预编译二进制 wheel（无编译链依赖），在 `python:3.12-slim` 多阶段构建中体积增量极小且为架构选型必选基座。
