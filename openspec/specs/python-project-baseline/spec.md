# python-project-baseline Specification

## Purpose

Defines the un-packaged Python 3.12 project baseline, deterministic dependency lockfile contract, offline smoke test harness, exploratory script exclusion, and minimal container packaging artifact for DataPilot.

## Requirements

### Requirement: Un-packaged Python 3.12 project baseline
The repository SHALL define a Python 3.12-compatible project manifest and reproducible dependency lockfile configured in non-packaged mode so quality checks execute reliably without imposing an application package directory layout.

#### Scenario: Locked dependency installation succeeds without application package source
- **WHEN** a developer or CI runner installs dependencies in locked mode on Python 3.12
- **THEN** the environment synchronizes cleanly from the lockfile with zero manual package path hacks and without requiring a `src/` or `app/` package directory

#### Scenario: Out-of-sync lockfile is rejected
- **WHEN** the project manifest specifies a dependency constraint that diverges from the lockfile
- **THEN** locked synchronization fails immediately with a non-zero exit status

### Requirement: Exploratory script preservation and exclusion
The project tooling configuration SHALL leave `handwrite_agent.py` unmodified and SHALL exclude it from automated linting, formatting, and static type checks.

#### Scenario: Automated quality checks bypass exploratory script
- **WHEN** lint, formatting, and static type checks run across the repository
- **THEN** `handwrite_agent.py` does not cause check failures despite containing unformatted code or uninstalled experimental imports

### Requirement: Offline smoke test harness and marker isolation
The repository SHALL provide at least one deterministic offline smoke test and register `eval` and `integration` test markers so offline CI runs stay isolated from future LLM evaluation or live warehouse suites.

#### Scenario: Default test execution succeeds without external secrets
- **WHEN** the default test suite runs in an environment with no LLM API keys or database credentials
- **THEN** all baseline smoke tests pass and no unknown-marker warnings are emitted

### Requirement: Minimal container baseline and ignore hygiene
The repository SHALL include a buildable `linux/amd64` container definition and ignore rules excluding virtual environments, caches, and local `.env` files from version control and container build contexts.

#### Scenario: Container image builds cleanly for linux/amd64
- **WHEN** a `linux/amd64` container build is executed from the repository root
- **THEN** the image builds successfully using locked dependencies and omits local virtual environments and transient cache artifacts
