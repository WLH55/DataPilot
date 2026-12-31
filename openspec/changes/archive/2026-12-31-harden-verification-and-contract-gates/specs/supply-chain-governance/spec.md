# Spec Delta

## MODIFIED Requirements

### Requirement: Automated Dependabot maintenance for uv and GitHub Actions
The repository SHALL configure Dependabot to open weekly update pull requests for the `uv` Python dependency ecosystem at `/`, the `npm` frontend dependency ecosystem at `/web`, and `github-actions` workflow references.

#### Scenario: Both Python lockfile and pinned Actions stay covered by Dependabot
- **WHEN** Dependabot schedules its weekly check on the repository
- **THEN** both `uv` dependencies at repository root and pinned GitHub Actions in `.github/workflows/` are tracked for updates

#### Scenario: Frontend web dependencies stay covered by Dependabot
- **WHEN** Dependabot schedules its weekly check on the repository
- **THEN** `npm`/`pnpm` dependencies under `/web` are tracked for weekly security and version updates
