# Design

## Context

See [proposal.md](./proposal.md) for motivation and capability boundaries.

Current repository constraints shaping this design:
- `WLH55/DataPilot` uses `master` as its default branch and currently holds only [ARCHITECTURE.md](../../../ARCHITECTURE.md), [handwrite_agent.py](../../../handwrite_agent.py), [README.md](../../../README.md), and `openspec/`.
- No application package directory (`src/` or `app/`) has been chosen yet, and [handwrite_agent.py](../../../handwrite_agent.py) must remain unmodified even though it contains unformatted code and external `langchain`/`langgraph` imports not present in the CI baseline.
- `WLH55` is a personal GitHub user account with mixed uppercase characters (`WLH55/DataPilot`), which affects OCI registry naming rules and `gitleaks-action` licensing behavior.

## Goals / Non-Goals

**Goals:**
- Make CI (`ci.yml`) and CD (`cd.yml`) immediately executable and green on Day 1 without imposing a premature application package layout.
- Enforce deterministic offline quality gates (`ruff`, `mypy`, `pytest` with coverage summary, `gitleaks`, `actionlint`, `docker build`) on Python 3.12 via `uv` and `uv.lock`.
- Implement trunk-based `ghcr.io` container delivery (`staging` on `master`, reviewer-gated `production` on `v*.*.*` tags) with Sigstore build provenance and SBOM attestations.
- Harden all workflows with 40-char commit SHA action pinning, top-level `permissions: {}`, per-job least-privilege scopes, and weekly Dependabot maintenance.

**Non-Goals:**
- Creating Phase 1 application directories (`src/datapilot/`, `app/`) or business modules (FastAPI, LangGraph, `sqlglot`, DuckDB).
- Implementing Phase 2 LLM evaluation/ablation workflows (`eval.yml`), golden datasets, or OpenSpec CI checks.
- Implementing concrete server deployment mechanics (SSH/VPS/Kubernetes rollout steps beyond an extensible deploy job boundary).

## Decisions

### 1. Un-packaged `uv` Baseline & `handwrite_agent.py` Isolation
- **Choice**: Configure `pyproject.toml` for Python `>=3.12,<3.13` (or `>=3.11` with CI pinned to `3.12`) with `[tool.uv] package = false`, dev dependencies (`ruff`, `mypy`, `pytest`, `pytest-cov`), a minimal `tests/test_smoke.py`, and explicit exclusions for `handwrite_agent.py` across `ruff`, `mypy`, and `coverage`.
- **Rationale**: `[tool.uv] package = false` allows `uv sync --locked` to resolve and lock tooling without requiring a buildable Python package directory. Pointing `[tool.mypy] files = ["tests"]` and `[tool.coverage.run] source = ["tests"]` ensures both `mypy` and `pytest --cov` execute real files cleanly today without failing on missing source directories or `handwrite_agent.py` imports; once the Phase 1 package directory is chosen, extending CI requires adding that single directory name to `files` and `source`.
- **Alternatives considered**:
  - *Scaffolding `src/datapilot/` immediately*: Rejected because the user has not yet finalized the project directory structure.
  - *Skipping `pyproject.toml` and gating CI on file existence*: Rejected because workflows would be untested no-ops until Phase 1.

### 2. Minimal `linux/amd64` Container Baseline
- **Choice**: Add a multi-stage `Dockerfile` (Python 3.12 slim base + `uv` binary copied from the pinned official `ghcr.io/astral-sh/uv` image) and `.dockerignore`. The baseline container installs locked runtime dependencies (empty in baseline, ready for Phase 1), verifies the Python 3.12 runtime via a smoke `CMD`, and avoids coupling to any `src/` path.
- **Rationale**: Enables real `docker build` verification in `ci.yml` (`push: false`) and real GHCR pushes + SBOM extraction in `cd.yml` right away. Restricting `platforms: linux/amd64` avoids slow QEMU `arm64` emulation on GitHub-hosted runners.
- **Alternatives considered**:
  - *Multi-arch `linux/amd64,linux/arm64`*: Rejected due to significantly slower QEMU build times in CI.
  - *Deferring `Dockerfile` until FastAPI lands*: Rejected because `cd.yml` container publishing and attestation cannot be verified without a buildable `Dockerfile`.

### 3. CI Workflow Design (`.github/workflows/ci.yml`)
- **Triggers & Concurrency**: Runs on `pull_request` (`branches: [master]`), `push` (`branches: [master]`), and `workflow_dispatch`. Uses:
  ```yaml
  concurrency:
    group: ${{ github.workflow }}-${{ github.ref }}
    cancel-in-progress: ${{ github.event_name == 'pull_request' }}
  ```
  so rapid PR commits cancel stale runs while `master` pushes always run to completion.
- **Job Topology** (all jobs set `permissions: { contents: read }` while workflow root sets `permissions: {}`):
  1. `quality`: `astral-sh/setup-uv` (`enable-cache: true`, `python-version: "3.12"`) → `uv sync --locked` → `uv run ruff check .` → `uv run ruff format --check .` → `uv run mypy` → `uv run pytest -m "not eval and not integration" --cov --cov-report=term-missing`. Reserving `-m "not eval and not integration"` establishes the offline CI boundary ahead of Phase 2.
  2. `secret-scan`: `actions/checkout` (`fetch-depth: 0`) → `gitleaks/gitleaks-action`. Works without `GITLEAKS_LICENSE` on personal account `WLH55/DataPilot`.
  3. `workflow-lint`: `actions/checkout` → `reviewdog/action-actionlint` with `reporter: local` and `fail_level: error`. Choosing `reporter: local` keeps permissions strictly read-only (`contents: read`) even on fork PRs, unlike `github-pr-review` or `curl | bash` scripts from mutable branches.
  4. `docker-check`: `docker/setup-buildx-action` → `docker/build-push-action` (`platforms: linux/amd64`, `push: false`, `cache-from/to: type=gha,mode=max`).

### 4. CD Workflow Design (`.github/workflows/cd.yml`)
- **Triggers**: `push` (`branches: [master]`, `tags: ['v*.*.*']`) and `workflow_dispatch` (optional tag/ref execution).
- **OCI Name Normalization**: Because `github.repository` is `WLH55/DataPilot`, the workflow derives a strictly lowercase `IMAGE_NAME` (e.g., `ghcr.io/wlh55/datapilot` or normalized `${{ github.repository }}` via shell `tr '[:upper:]' '[:lower:]'`) before passing `subject-name` to `actions/attest` and `images` to `docker/metadata-action`.
- **Two Environment-Scoped Publish Jobs + Extensible Deploy Boundary**:
  1. `publish-staging` (`if: github.event_name == 'push' && github.ref == 'refs/heads/master'`, `environment: staging`): builds `linux/amd64`, pushes `:sha-<short>` and `:edge` tags to `ghcr.io`, generates an SPDX SBOM JSON with `anchore/sbom-action`, and posts provenance + SBOM attestations via `actions/attest` targeting `subject-digest: ${{ steps.build.outputs.digest }}`.
  2. `publish-production` (`if: startsWith(github.ref, 'refs/tags/v')`, `environment: production`): blocks on GitHub `production` Environment reviewers if configured; pushes semver tags (`vX.Y.Z`, `X.Y.Z`, `X.Y`) and `:latest` to `ghcr.io`, posts provenance + SBOM attestations via `actions/attest`, and creates a GitHub Release via `softprops/action-gh-release` (`generate_release_notes: true`).
  3. `deploy` placeholder job (`needs: [publish-staging, publish-production]`, `if: always() && (needs.publish-staging.result == 'success' || needs.publish-production.result == 'success') && vars.DEPLOY_ENABLED == 'true'`): gated off by default until runtime infrastructure is provisioned, avoiding pipeline failures while giving future server/VPS rollout an exact attachment point.
- **Job Permissions**: `publish-staging` grants `contents: read`, `packages: write`, `id-token: write`, `attestations: write`; `publish-production` adds `contents: write` solely for GitHub Release creation.

### 5. Supply-Chain Hardening & Dependabot (`.github/dependabot.yml`)
- **Action Pinning**: All third-party `uses:` entries in `ci.yml` and `cd.yml` MUST resolve to current verified 40-char commit SHAs at apply time (via `gh api` / `git ls-remote`) with inline `# vX.Y.Z` annotations—never fabricated hashes.
- **Dependabot**: Configure weekly `package-ecosystem: "uv"` (at `/`, with optional cooldown aligned to security/release hygiene) and weekly `package-ecosystem: "github-actions"` (at `/`) so pinned Action SHAs and `uv.lock` receive automated PR updates.

## Risks / Trade-offs

- **[Risk] `gitleaks/gitleaks-action` requires `GITLEAKS_LICENSE` if the repository is transferred to a GitHub Organization** → Mitigation: Document this boundary; while under personal account `WLH55`, no license is needed, and if transferred to an organization later, either configure the free org `GITLEAKS_LICENSE` secret or swap to the open-source `gitleaks` CLI binary.
- **[Risk] First `uv sync --locked` / `docker build` fails if `uv.lock` is omitted or out of sync on Windows vs Linux** → Mitigation: Generate `uv.lock` via `uv lock` during apply (which locks cross-platform wheels cleanly) and verify `uv sync --locked` before pushing.
- **[Risk] `cd.yml` push/release fails on first run if GitHub repository `Environment` or GHCR `GITHUB_TOKEN` workflow permissions are restricted** → Mitigation: Include explicit GitHub repository settings verification steps (`Environments: staging / production`, `Actions -> General -> Read and write` or explicit job token permissions) in `tasks.md`.
- **[Risk] `production` release job builds a fresh container rather than promoting the exact `staging` digest** → Mitigation: Acceptable for initial baseline because `v*.*.*` tag is checked out cleanly and produces its own signed digest + SBOM; can be evolved to digest re-tagging via `crane`/`skopeo` later if strict promotion-by-digest is needed.

## Migration / Rollout Plan

1. **Apply baseline & workflows**: Implement `pyproject.toml`, `uv.lock`, `.gitignore`, `.dockerignore`, `Dockerfile`, `tests/test_smoke.py`, `.github/dependabot.yml`, `.github/workflows/ci.yml`, and `.github/workflows/cd.yml` on a feature branch (or PR to `master`).
2. **Local pre-flight checks**: Run `uv lock --check`, `uv sync --locked`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy`, `uv run pytest -m "not eval and not integration" --cov`, and `docker build` locally.
3. **GitHub repository configuration**: Create `staging` and `production` (with Required Reviewers) Environments, enable Dependabot alerts/security updates, and configure `master` branch protection requiring `ci.yml` status checks.
4. **Live smoke validation**: Open a PR to verify all `ci.yml` jobs pass, merge to `master` to verify `staging` GHCR push + attestations, and optionally tag `v0.1.0` to validate gated `production` release creation.
