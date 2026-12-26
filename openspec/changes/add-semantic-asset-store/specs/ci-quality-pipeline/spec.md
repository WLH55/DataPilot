# Spec Delta

## ADDED Requirements

### Requirement: Ephemeral PostgreSQL for storage tests
The CI `quality` job SHALL start a throwaway PostgreSQL 17 service container for the offline test run and expose its connection to tests. Storage tests MUST execute against it in CI and MUST NOT be silently skipped there; in local runs without a configured test database they SHALL be skipped.

#### Scenario: Storage tests run against the CI database
- **WHEN** CI runs the offline pytest suite
- **THEN** tests that require PostgreSQL connect to the service container and execute rather than being reported as skipped

#### Scenario: Missing test database fails CI instead of skipping
- **WHEN** the test database connection setting is absent while running inside GitHub Actions
- **THEN** PostgreSQL-dependent tests fail with an explicit configuration error

#### Scenario: Local run without database skips storage tests
- **WHEN** a developer runs the offline suite locally without configuring a test database
- **THEN** PostgreSQL-dependent tests are skipped and all other tests still run
