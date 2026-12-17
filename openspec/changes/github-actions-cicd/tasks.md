# Tasks

## 1. Python 3.12 & Container Baseline

- [x] 1.1 Create `.gitignore` and `.dockerignore` excluding `.venv/`, Python/pytest/ruff/mypy caches, `.env*` secrets, and local IDE artifacts; verify via `git status` that `ARCHITECTURE.md`, `handwrite_agent.py`, and `openspec/` remain clean and unmodified.
- [x] 1.2 Create `pyproject.toml` with Python `3.12` requirement, `[tool.uv] package = false`, dev dependencies (`ruff`, `mypy`, `pytest`, `pytest-cov`), `eval`/`integration` markers, coverage configuration targeting `tests` (omitting `handwrite_agent.py`), and `ruff`/`mypy` exclusions for `handwrite_agent.py`; generate `uv.lock` via `uv lock` and verify `uv sync --locked` succeeds.
- [x] 1.3 Create `tests/test_smoke.py` with offline smoke tests checking Python `>=3.12` and registered markers; verify `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, and `uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing` all pass with zero errors or unknown-marker warnings.
- [x] 1.4 Create a minimal multi-stage `linux/amd64` `Dockerfile` (Python `3.12-slim` + pinned `uv` image running `uv sync --locked --no-dev` and a smoke Python entrypoint) and verify `docker build --platform linux/amd64 -t datapilot:smoke .` succeeds (or verify buildability via CI `docker-check` if no local Docker daemon is running).

## 2. Supply-Chain Governance & CI Pipeline

- [x] 2.1 Query and verify the latest released 40-character commit SHAs via `gh api` or `git ls-remote` for all required actions (`actions/checkout`, `astral-sh/setup-uv`, `gitleaks/gitleaks-action`, `reviewdog/action-actionlint`, `docker/setup-buildx-action`, `docker/login-action`, `docker/metadata-action`, `docker/build-push-action`, `anchore/sbom-action`, `actions/attest`, `softprops/action-gh-release`) so no unverified hashes are used.
- [x] 2.2 Create `.github/dependabot.yml` configuring weekly update schedules for `uv` (`/`) and `github-actions` (`/`); verify YAML syntax and ensure all ecosystem targets match repository manifests.
- [x] 2.3 Create `.github/workflows/ci.yml` with workflow-level `permissions: {}`, PR-only concurrency cancellation, SHA-pinned actions, and `contents: read` jobs (`quality`, `secret-scan`, `workflow-lint`, `docker-check`); verify `ci.yml` passes `actionlint` validation (locally or via container) and every external `uses:` is a 40-char commit SHA with a version comment.

## 3. CD Release Pipeline & Repository Setup

- [x] 3.1 Create `.github/workflows/cd.yml` with workflow-level `permissions: {}`, lowercase `ghcr.io` image name normalization, `publish-staging` (`master` push → `staging` Environment → `:sha-<short>` & `:edge` push + SPDX SBOM + `actions/attest`), `publish-production` (`v*.*.*` tag → `production` Environment → semver & `:latest` push + attestations + GitHub Release), and an off-by-default `deploy` job boundary; verify `cd.yml` passes `actionlint` validation and SHA-pinning inspection.
- [x] 3.2 Update `README.md` with a concise CI/CD workflow overview, local verification commands (`uv sync --locked`, `ruff`, `mypy`, `pytest`), and one-time GitHub Environment/branch-protection setup instructions; verify documented local commands run cleanly.
- [x] 3.3 Configure `WLH55/DataPilot` GitHub repository settings (`staging` Environment, `production` Environment with required reviewers, Actions/GHCR token permissions, and `master` branch protection requiring `ci.yml` checks) via GitHub UI or `gh api` and verify settings are active.

## 4. End-to-End Pipeline Verification

- [x] 4.1 Push changes on a branch, open a pull request to `master`, and verify all `ci.yml` checks (`quality`, `secret-scan`, `workflow-lint`, `docker-check`) pass on GitHub Actions with PR concurrency cancellation working and zero GHCR pushes.
- [x] 4.2 Merge the pull request to `master` and verify `cd.yml` `publish-staging` completes under `staging`, pushes `:sha-<short>` and `:edge` to `ghcr.io/wlh55/datapilot`, and passes `gh attestation verify` against the published digest (and optionally verify a `v0.1.0` tag pauses on `production` approval before releasing).
