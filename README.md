# DataPilot

智能问数 Data Agent。

## 开发环境与本地验证

项目基于 **Python 3.12** 与 **`uv`** 管理依赖（当前为 Phase 1 前置基线，`[tool.uv] package = false`）：

```bash
# 1. 按锁文件同步开发依赖
uv sync --locked

# 2. 一键离线验证 + 风险分级证据单（内部依次运行 ruff / mypy / pytest）
uv run python scripts/verify.py

# （或分步执行）
# 2a. 代码规范与格式检查
uv run ruff check .
uv run ruff format --check .

# 2b. 静态类型检查
uv run mypy

# 2c. 离线单元测试与覆盖率报告（排除 eval 与 integration 标记）
uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing

# 5. 本地验证 linux/amd64 容器打包
docker build --platform linux/amd64 -t datapilot:smoke .
docker run --rm --platform linux/amd64 datapilot:smoke
```

## CI/CD 流水线概览

| 流水线 | 触发条件 | 主要动作 |
| :--- | :--- | :--- |
| **CI** (`.github/workflows/ci.yml`) | 提 PR 到 `dev` / `master`、推送 `dev` / `master`、手动触发 | 并行执行 `quality`（ruff / mypy / offline pytest）、`secret-scan`（gitleaks）、`workflow-lint`（actionlint）、`docker-check`（试打包不推送）；PR 并发自动取消旧运行 |
| **PR Risk Triage** (`.github/workflows/pr-risk-triage.yml`) | PR 打开、更新、重新打开 | 按 `.github/risk-rules.json` 自动打 `risk:red` / `risk:yellow` / `risk:green` 标签并更新审查指引评论 |
| **CD — Staging** (`.github/workflows/cd.yml`) | 合并 / 推送到 `master` | 在 `staging` Environment 构建并推送 `ghcr.io/wlh55/datapilot:sha-<short>` 与 `:edge`，生成 SPDX SBOM 并签发 Sigstore 构建溯源与 SBOM 证明 |
| **CD — Production** (`.github/workflows/cd.yml`) | 推送 `v*.*.*` 语义化标签 | 经 `production` Environment 人工审批后，推送 `:vX.Y.Z`、`:X.Y.Z`、`:X.Y` 与 `:latest`，附加防伪证明并自动创建 GitHub Release |
| **Dependabot** (`.github/dependabot.yml`) | 每周一自动检查 | 自动为 `uv` 依赖与 SHA 锁定的 GitHub Actions 提交更新 PR |

## GitHub 仓库一次性初始化配置

在 GitHub 仓库 **Settings** 中完成以下配置即可激活完整保护与发布门禁：

1. **Environments**：
   - 创建 `staging` 环境（无强制审批）。
   - 创建 `production` 环境，勾选 **Required reviewers** 并添加仓库维护者（`WLH55`）。
2. **Branch Protection (`master`)**：
   - 启用 **Require a pull request before merging**。
   - 启用 **Require status checks to pass before merging**，勾选 `quality`、`secret-scan`、`workflow-lint`、`docker-check`。
3. **Actions & Packages**：
   - 所有 workflow 顶层均声明 `permissions: {}`，由各 job 按最小权限原则单独申请 `contents`、`packages`、`id-token`、`attestations`、`artifact-metadata`。
4. **镜像防伪校验（可选）**：
   ```bash
   gh attestation verify oci://ghcr.io/wlh55/datapilot:<tag-or-digest> --owner WLH55
   ```
