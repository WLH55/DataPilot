## ADDED Requirements

### Requirement: Frontend static typecheck and production build gate
The CI workflow SHALL include a `web-quality` job running on Node 22 and `pnpm` that installs frontend dependencies with `--frozen-lockfile` in `web/` and verifies both TypeScript type checking (`pnpm typecheck`) and Vite production bundling (`pnpm build`) on pull requests and branch pushes targeting `master` or `dev`.

#### Scenario: TypeScript error or broken Vite build fails CI
- **WHEN** a pull request introduces a TypeScript type error or import failure inside `web/src/`
- **THEN** the `web-quality` CI job exits non-zero and blocks merge

#### Scenario: Valid frontend commit passes web-quality job
- **WHEN** a commit with a valid `web/pnpm-lock.yaml`, clean TypeScript types, and valid Vite bundle runs CI
- **THEN** the `web-quality` job completes with exit code `0`
