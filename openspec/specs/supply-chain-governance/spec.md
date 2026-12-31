# supply-chain-governance Specification

## Purpose

Defines repository-wide CI/CD supply-chain security controls across GitHub Actions workflows, enforcing immutable Action commit SHA pinning, least-privilege token permissions, and automated dependency updates.

## Requirements

### Requirement: Full commit SHA pinning for third-party Actions
All third-party `uses:` references in `.github/workflows/*.yml` SHALL specify an immutable 40-character Git commit SHA rather than a mutable branch or version tag, accompanied by a trailing version comment for readability.

#### Scenario: Workflow audit rejects mutable action tags
- **WHEN** `.github/workflows/` files are inspected for third-party `uses:` directives
- **THEN** every external action reference resolves to a 40-character hexadecimal commit SHA with a version tag comment

### Requirement: Least-privilege workflow and job permissions
Every GitHub Actions workflow SHALL set `permissions: {}` at the top level and grant only the minimal scopes required by each individual job.

#### Scenario: CI jobs run with read-only or empty write privileges
- **WHEN** the CI workflow executes lint, test, secret scan, and dry-run Docker build jobs
- **THEN** no CI job is granted `packages: write`, `contents: write`, or `id-token: write` permissions

#### Scenario: Elevated registry and attestation scopes stay isolated to CD publish jobs
- **WHEN** the CD workflow runs image publishing, provenance attestation, or release creation
- **THEN** `packages: write`, `attestations: write`, `id-token: write`, and `contents: write` are scoped solely to the specific jobs requiring them

### Requirement: Automated Dependabot maintenance for uv and GitHub Actions
The repository SHALL configure Dependabot to open weekly update pull requests for the `uv` Python dependency ecosystem at `/`, the `npm` frontend dependency ecosystem at `/web`, and `github-actions` workflow references.

#### Scenario: Both Python lockfile and pinned Actions stay covered by Dependabot
- **WHEN** Dependabot schedules its weekly check on the repository
- **THEN** both `uv` dependencies at repository root and pinned GitHub Actions in `.github/workflows/` are tracked for updates

#### Scenario: Frontend web dependencies stay covered by Dependabot
- **WHEN** Dependabot schedules its weekly check on the repository
- **THEN** `npm`/`pnpm` dependencies under `/web` are tracked for weekly security and version updates
