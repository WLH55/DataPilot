# Proposal

## Why

当前 `src/datapilot/` 仅包含 10 个空包骨架（0 行运行时业务代码），而下游的 SQL AST 安全护栏（`data/`）、PostgreSQL 持久化（`db/`）、语义检索（`semantic/`）、Agent 主循环（`agent/`）与前端交互接口（`api/` / `web/`）均单向依赖 `core/` 中的全局契约。率先交付高内聚、体量控制在红区人工审查上限（~300 行实现代码）以内的 `core/` 全局契约与安全基座，可在零外部数据库/模型依赖下用离线单测锁死系统的权限边界、防 XSS 可视化标准、密码加密锁与三档失败处置语义，消除后续各模块并行开发的接口返工。

## What Changes

- 引入最小核心运行时依赖（`pydantic>=2.10`、`pydantic-settings>=2.7`、`cryptography>=44.0`），并将 `tests/unit/test_architecture_boundaries.py` 对 `src/datapilot/core/` 的导入检查从黑名单升级为**严格白名单门禁**（仅允许 Python 标准库、`datapilot.core` 内部模块及上述三个基础库，零 Web/DB/Agent/数仓驱动依赖）。
- 新增最小基础安全配置与凭据加解密模块：仅定义当前实际使用的基础环境标识与加密主密钥配置（不预留未开发模块的空壳配置），基于 `cryptography.fernet.MultiFernet` 实现支持多密钥平滑轮换的数仓密码对称加密与解密，确保密钥与密文在日志/序列化中不泄漏明文。
- 新增应用层身份与数据权限契约（`UserContext`、`TableGrant`、`RowFilter`）：默认无授权即拒绝（Fail-Closed）；每张授权表强制显式列出允许访问的列名（禁止 `*` 通配符以防数仓加列静默漏敏）并单独标记 `pii_columns`；行级权限采用强类型结构化条件（列名 + `eq`/`in` + 字面量值元组，多条按 `AND` 组合），自动生成与声明顺序无关的确定性 SHA-256 `rls_policy_hash`。
- 新增数据对象血缘元数据（`DataObjectMeta`、`ColumnMeta`）与纯数据图表契约（`ChartSpec`）及图表资格矩阵：列元数据显式承载逻辑类型（时间/维度/数值等）与三态可加性（`additive` / `semi_additive` / `non_additive` / `none`）；`ChartSpec` 禁止额外未声明字段并拦截任何 JS 函数或脚本载荷以根除存储型 XSS；由 `core/` 作为单一事实源校验图表与指标可加性的匹配合法性，并计算当前数据允许前端 0ms 秒切的合法图表类型清单（`eligible_chart_types`）。
- 新增运行策略契约（`HarnessPolicy`）与三档分类异常体系（`DataPilotError`）：预置 `FAST_POLICY`（12 步上限）与 `DEEP_POLICY`（25 步上限），内置 5 类防死循环硬刹车阈值并统一强制开启 0-Token 数字溯源核对；按“瞬态退避重试（`RetryableTransientError`） / 工具或护栏打回局部修正（`RecoverableToolError`） / 触碰红线或无数据诚实拒答（`FailClosedError`）”建立三档异常基类。

## Capabilities

### New Capabilities
- `core-access-and-credential-security`: 最小安全配置、`MultiFernet` 多密钥平滑轮换凭据加解密，以及基于显式列白名单、结构化行过滤与确定性 `rls_policy_hash` 的 `UserContext` 数据访问权限契约。
- `data-lineage-and-chart-contracts`: 携带三态可加性与上游血缘的 `DataObjectMeta` 数据对象契约、零 JS 防 XSS 的纯数据 `ChartSpec` 图表契约，以及统一的图表资格矩阵校验与合法可切换图表计算。
- `agent-harness-and-error-contracts`: `FAST_POLICY` / `DEEP_POLICY` 双模运行策略与 5 类硬刹车阈值契约、三档失败处置异常分类体系，以及 `core/` 严格导入白名单架构边界保障。

### Modified Capabilities
<!-- 当前 openspec/specs/ 下尚无已归档的主规格，无存量规格需求变更。 -->

## Impact

- **依赖与打包（`pyproject.toml` / `uv.lock`）**：`[project].dependencies` 新增 `pydantic`、`pydantic-settings`、`cryptography` 并锁定 `uv.lock`，`Dockerfile` 多阶段构建自动同步运行时依赖。
- **核心代码（`src/datapilot/core/`，红区）**：新增配置与凭据加密、权限上下文、数据血缘与图表资格契约、运行策略与三档异常实现及包级公共导出（`__init__.py`），确保红区 `security.py` 控制在 250 物理行以内、全包可执行语句不超过 350 条（`ruff format` 物理总行数 ≤ 550 行）。
- **离线单元测试（`tests/unit/`）**：升级 `test_architecture_boundaries.py` 为 `core/` 白名单强校验，并新增覆盖 `MultiFernet` 密钥轮换、权限哈希与显式白名单、`ChartSpec` XSS 红队载荷拦截、三态可加性图表资格矩阵、运行策略及异常分类的离线单元测试集。
