## MODIFIED Requirements

### Requirement: One-command local evidence verifier
The repository SHALL provide `scripts/verify.py` to classify changed files, run the offline Python quality checks (`ruff check`, `ruff format --check`, `mypy`, `pytest` excluding `eval` and `integration` with coverage output), conditionally run frontend checks (`pnpm typecheck` and `pnpm build` in `web/`) whenever `web/` files are present in the change set and `web/package.json` exists, and print a compact Markdown evidence card.

#### Scenario: Advisory size warning does not block passing checks
- **WHEN** non-excluded changed lines exceed 400 and all quality checks pass
- **THEN** `scripts/verify.py` MUST print a split warning in the evidence card and exit with code `0`

#### Scenario: Failing check blocks verification
- **WHEN** any Python or triggered frontend quality check returns a non-zero exit code
- **THEN** `scripts/verify.py` MUST mark that check failed in the evidence card and exit non-zero

#### Scenario: Frontend changes automatically trigger web typecheck and build
- **WHEN** a local change modifies files under `web/` and `scripts/verify.py` runs
- **THEN** `scripts/verify.py` MUST execute `pnpm typecheck` and `pnpm build` in `web/` and report their pass/fail status in the evidence card

#### Scenario: Backend-only changes skip frontend build overhead
- **WHEN** a local change touches no files under `web/` and `scripts/verify.py` runs
- **THEN** `scripts/verify.py` MUST run only the Python offline checks and omit frontend build steps

### Requirement: Offline CI covers dev and master branches
`.github/workflows/ci.yml` SHALL trigger `pull_request` and `push` quality checks on both `master` and `dev`.

#### Scenario: Pull request targeting dev triggers CI
- **WHEN** a pull request is opened or updated against `dev`
- **THEN** the CI workflow MUST run `quality`, `web-quality`, `secret-scan`, `workflow-lint`, and `docker-check`
