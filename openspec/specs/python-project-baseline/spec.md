# python-project-baseline Specification

## Purpose

Defines the Python 3.12 `src/`-layout project baseline, deterministic dependency lockfile contract, offline unit test harness and marker isolation, exploratory script exclusion, and minimal container packaging artifact for DataPilot.

## Requirements

### Requirement: Python 3.12 project baseline
The repository SHALL define a Python 3.12-compatible project manifest (`src/datapilot` package layout) and reproducible dependency lockfile so quality checks and wheel builds execute reliably.

#### Scenario: Locked dependency installation succeeds
- **WHEN** a developer or CI runner installs dependencies in locked mode on Python 3.12
- **THEN** the environment synchronizes cleanly from the lockfile with zero manual package path hacks

#### Scenario: Out-of-sync lockfile is rejected
- **WHEN** the project manifest specifies a dependency constraint that diverges from the lockfile
- **THEN** locked synchronization fails immediately with a non-zero exit status

### Requirement: Exploratory script preservation and exclusion
The project tooling configuration SHALL leave `handwrite_agent.py` unmodified and SHALL exclude it from automated linting, formatting, and static type checks.

#### Scenario: Automated quality checks bypass exploratory script
- **WHEN** lint, formatting, and static type checks run across the repository
- **THEN** `handwrite_agent.py` does not cause check failures despite containing unformatted code or uninstalled experimental imports

### Requirement: Offline test harness and marker isolation
The repository SHALL organize offline unit tests under `tests/unit/` and register `eval` and `integration` test markers with strict marker enforcement so offline CI runs stay isolated from future LLM evaluation or live warehouse suites.

#### Scenario: Default test execution succeeds without external secrets
- **WHEN** the default test suite runs in an environment with no LLM API keys or database credentials
- **THEN** all offline unit tests pass and no unknown-marker warnings are emitted

### Requirement: Minimal container baseline and ignore hygiene
The repository SHALL include a buildable `linux/amd64` container definition and ignore rules excluding virtual environments, caches, and local `.env` files from version control and container build contexts.

#### Scenario: Container image builds cleanly for linux/amd64
- **WHEN** a `linux/amd64` container build is executed from the repository root
- **THEN** the image builds successfully using locked dependencies and omits local virtual environments and transient cache artifacts
