# Proposal

## Why

DataPilot currently only contains architecture documentation ([ARCHITECTURE.md](../../../ARCHITECTURE.md)), an exploratory practice script ([handwrite_agent.py](../../../handwrite_agent.py)), and OpenSpec configuration, with no automated verification or delivery pipeline. Establishing a GitHub Actions CI/CD foundation before Phase 1 feature development ensures every subsequent change is automatically linted, type-checked, tested offline, scanned for leaked credentials, and validated for container packaging without prematurely locking in an application package directory layout.

## What Changes

- Introduce an un-packaged Python 3.12 + `uv` project baseline (`pyproject.toml` with `[tool.uv] package = false`, `uv.lock`, `.gitignore`, and a minimal smoke test suite in `tests/`) so CI runs green immediately while leaving the future application directory structure undecided and keeping `handwrite_agent.py` untouched and excluded from automated checks.
- Add a minimal buildable `linux/amd64` `Dockerfile` baseline so container builds can be verified on every pull request and published during delivery.
- Add `.github/workflows/ci.yml` running on pull requests to `master`, pushes to `master`, and manual dispatch: `ruff` lint/format checks, `mypy` type checking, offline `pytest` with coverage summary (reserving `eval` and `integration` test markers for Phase 2), `gitleaks` secret scanning, `actionlint` workflow static validation, and non-pushing Docker build verification.
- Add `.github/workflows/cd.yml` implementing trunk-based container delivery and semantic version releases: pushes to `master` publish `:sha` and `:edge` images to GitHub Container Registry (`ghcr.io`) under the `staging` environment, while `v*.*.*` tags pass a `production` GitHub Environment approval gate to publish versioned/`:latest` images, attach Sigstore build provenance and SBOM attestations, generate a GitHub Release, and expose an extensible deploy hook.
- Enforce workflow supply-chain security across all GitHub Actions: full commit SHA pinning, minimal `permissions` declarations, and automated weekly dependency/action updates via `.github/dependabot.yml`.
- Defer Phase 2 LLM golden-dataset/ablation evaluation workflows (`eval.yml`) and OpenSpec CI validation until Phase 2 evaluation assets are introduced.

## Capabilities

### New Capabilities
- `python-project-baseline`: Un-packaged Python 3.12 + `uv` project metadata, dependency locking, ignore rules, minimal smoke test harness with offline/eval marker separation, practice-script exclusion, and minimal `linux/amd64` container baseline.
- `ci-quality-pipeline`: Pull request and `master` continuous integration checks covering code style, formatting, static typing, offline tests, secret leakage prevention, workflow linting, and container build verification.
- `cd-release-pipeline`: Trunk-based `staging` image delivery on `master`, Environment-gated `production` releases on `v*.*.*` tags with `ghcr.io` publishing, GitHub Release creation, and extensible deployment hooks.
- `supply-chain-governance`: GitHub Actions commit-SHA pinning, least-privilege token permissions, Sigstore build provenance and SBOM attestations, and automated Dependabot updates for `uv` and `github-actions`.

### Modified Capabilities
<!-- No existing capabilities exist in openspec/specs/. -->

## Impact

- **Repository Root**: Adds `pyproject.toml`, `uv.lock`, `.gitignore`, `Dockerfile`, and `tests/test_smoke.py`; leaves `ARCHITECTURE.md`, `README.md`, and `handwrite_agent.py` unmodified.
- **GitHub Configuration**: Adds `.github/workflows/ci.yml`, `.github/workflows/cd.yml`, and `.github/dependabot.yml`.
- **GitHub Repository Settings (Post-Apply Operational Setup)**: Requires configuring GitHub Environments (`staging`, `production` with required reviewers) and ensuring repository Actions/GHCR workflow permissions allow package publishing and OIDC attestations.
