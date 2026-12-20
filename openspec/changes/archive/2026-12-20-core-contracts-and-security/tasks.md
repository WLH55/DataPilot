# Tasks

## 1. 依赖锁定与 core 导入白名单门禁

- [x] 1.1 在 `pyproject.toml` 的 `[project].dependencies` 中声明 `pydantic>=2.10.0`、`pydantic-settings>=2.7.0` 与 `cryptography>=44.0.0`，执行 `uv lock` 与 `uv sync --locked` 同步锁文件并验证三项依赖可在离线环境正常导入
- [x] 1.2 升级 `tests/unit/test_architecture_boundaries.py` 对 `src/datapilot/core/` 的导入检查为严格白名单校验（仅允许 Python 标准库、`datapilot.core` 及 `pydantic` / `pydantic_settings` / `cryptography`，同时覆盖绝对与相对越界导入），运行 `uv run pytest tests/unit/test_architecture_boundaries.py` 验证边界门禁与越界反例自测全部通过

## 2. 三档错误分类与双模运行策略契约

- [x] 2.1 创建 `src/datapilot/core/errors.py` 与 `src/datapilot/core/policy.py`，实现三档处置枚举与异常基类（`FailureDisposition`、`DataPilotError`、`RetryableTransientError`、`RecoverableToolError`、`FailClosedError`）以及不可变 `HarnessPolicy`（强制 `enforce_number_provenance=True`、5 类正整数硬刹车阈值、`FAST_POLICY` 与 `DEEP_POLICY` 预置常量），运行 `uv run mypy src/datapilot/core` 验证零静态类型错误
- [x] 2.2 新增 `tests/unit/test_core_errors_and_policy.py` 验证三档异常分类互斥性、快慢双档能力开关与步数上限（12 vs 25）、以及尝试关闭数字溯源或传入非正数刹车阈值时的校验拒绝行为，运行 `uv run pytest tests/unit/test_core_errors_and_policy.py` 验证全部通过

## 3. 最小安全配置、多密钥凭据加密与员工权限上下文

- [x] 3.1 创建 `src/datapilot/core/security.py`，实现最小 `CoreSettings`（仅含 `app_env` 与 `SecretStr` 类型的 `secret_keys`）、基于 `MultiFernet` 的 `CredentialCipher`（多密钥平滑轮换加解密、非法密文统一抛 `FailClosedError`、防泄漏 `__repr__`），以及 `RowFilter`、`TableGrant`（禁空与禁 `*` 显式列白名单、`pii_columns`）和 `UserContext`（默认拒绝查表与顺序无关的 SHA-256 `rls_policy_hash`），运行 `uv run mypy src/datapilot/core/security.py` 验证通过
- [x] 3.2 新增 `tests/unit/test_core_security.py` 覆盖新旧密钥轮换解密兼容、篡改密文拦截、配置与加密器字符串掩码防泄漏、缺失/非法主密钥启动拦截、未授权表默认拒绝、`*` 通配符拦截，以及不同声明顺序下 `rls_policy_hash` 一致性与权限变更敏感性，运行 `uv run pytest tests/unit/test_core_security.py` 验证全部通过

## 4. 数据对象血缘契约、纯数据防 XSS 图表与资格矩阵

- [x] 4.1 创建 `src/datapilot/core/contracts.py` 实现 `LogicalDataType`、`Additivity`、`ColumnMeta`、`DataObjectMeta`（含上游血缘与重复列名拦截）、`ChartType`、`ChartEncodings`、`ChartSpec`（`extra="forbid"` + 脚本载荷拦截防 XSS）以及 `eligible_chart_types` / `validate_chart_eligibility` 图表资格矩阵纯函数，并在 `src/datapilot/core/__init__.py` 统一导出公共契约，运行 `uv run mypy src/datapilot/core` 验证通过
- [x] 4.2 新增 `tests/unit/test_core_contracts.py` 覆盖血缘元数据与重名列拒绝、`ChartSpec` 对 `function()` / `=>` / `javascript:` / `<script>` / `onload=` 及野生字段的红队拦截、不可加比率列与无时间轴半可加列禁用饼图/堆叠图的资格校验、缺失列报错及合法可秒切图表清单计算，运行 `uv run pytest tests/unit/test_core_contracts.py` 验证全部通过

## 5. 全量离线门禁与红区代码体积核验

- [x] 5.1 核验 `src/datapilot/core/` 代码体量（红区 `security.py` ≤ 250 物理行、全包可执行语句 ≤ 350 条、格式化物理总行数 ≤ 550 行），并按序执行 `uv sync --locked`、`uv run ruff check .`、`uv run ruff format --check .`、`uv run mypy` 与 `uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing`，确认全部离线 CI 门禁零告警通过且 `src/datapilot/core` 测试覆盖率 ≥ 95%

## Workflow follow-up

- 完成实施并经人工红区代码审查（及可选的本地 `ocr` 审查）通过后，执行 `/opsx-archive` 将 `core-contracts-and-security` 归档合并至 `openspec/specs/`。
