# Spec Delta

## MODIFIED Requirements

### Requirement: Shared PR and local risk classification
The repository SHALL define file risk tiers (`red`, `yellow`, `green`), an advisory diff line threshold (`400`), and size-exclusion patterns in `.github/risk-rules.json` as a single source of truth shared by local verification and GitHub PR triage. `red_patterns` SHALL cover security-critical data execution, authentication/session isolation, and verification guardrail files—specifically `src/datapilot/data/duckdb_executor.py`, `src/datapilot/data/executor.py`, `src/datapilot/data/parquet_store.py`, `src/datapilot/api/deps.py`, `src/datapilot/api/settings.py`, `src/datapilot/memory/session_store.py`, `tests/unit/test_architecture_boundaries.py`, `tests/conftest.py`, and `scripts/verify.py`—in addition to existing guardrails, adapters, core security, agent, db, workflow, Dockerfile, and `pyproject.toml` patterns (without obsolete `data/.*sandbox` patterns), while keeping ordinary business routes (`src/datapilot/api/routes/*`) in `yellow`.

#### Scenario: Red precedence over green
- **WHEN** a changed file matches both a `red_patterns` rule and a `green_patterns` rule (such as `tests/unit/test_architecture_boundaries.py` or `tests/conftest.py`, which also match `^tests/` in `green_patterns`)
- **THEN** the file MUST be classified as `red`

#### Scenario: Data execution, auth, and session isolation files classify as red
- **WHEN** a change modifies `src/datapilot/data/duckdb_executor.py`, `src/datapilot/data/executor.py`, `src/datapilot/data/parquet_store.py`, `src/datapilot/api/deps.py`, `src/datapilot/api/settings.py`, `src/datapilot/memory/session_store.py`, or `scripts/verify.py`
- **THEN** the file MUST be classified as `red`

#### Scenario: Ordinary business API routes remain yellow
- **WHEN** a change modifies `src/datapilot/api/routes/assets.py` without touching any red-zone path
- **THEN** the file MUST be classified as `yellow`

#### Scenario: Lockfiles excluded from size warning
- **WHEN** a change modifies `uv.lock` with 500 lines and 10 lines in `src/datapilot/core/__init__.py`
- **THEN** the size warning threshold MUST evaluate only the 10 non-excluded lines and MUST NOT emit a >400-line warning
