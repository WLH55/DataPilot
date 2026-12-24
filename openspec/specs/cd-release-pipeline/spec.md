# cd-release-pipeline Specification

## Purpose

Defines the trunk-based continuous delivery pipeline for publishing `staging` container images from `master` and Environment-gated `production` container releases with attestations on `v*.*.*` tags.

## Requirements

### Requirement: Staging container delivery on master push
On pushes to `master`, the CD workflow SHALL execute under the `staging` GitHub Environment, build the `linux/amd64` container image, and push `:sha-<short>` and `:edge` tags to `ghcr.io` using a strictly lowercase image name without creating a GitHub Release.

#### Scenario: Merge to master publishes staging image tags
- **WHEN** a commit is pushed to `master`
- **THEN** the `staging` delivery job builds and pushes `:sha-<short>` and `:edge` tags to `ghcr.io` and skips GitHub Release creation

### Requirement: Approval-gated production release on semantic tags
On pushes matching `v*.*.*` tags, the CD workflow SHALL execute under the `production` GitHub Environment gate, publish versioned image tags and `:latest` to `ghcr.io`, and create a GitHub Release with generated release notes.

#### Scenario: Semantic version tag awaits production environment approval
- **WHEN** a tag matching `v*.*.*` is pushed to the repository and the `production` environment requires reviewers
- **THEN** the production release job pauses until authorized approval is granted before pushing `:latest`/versioned tags or creating the GitHub Release

#### Scenario: Approved semantic tag publishes release and container tags
- **WHEN** the `production` release job runs for tag `v0.1.0`
- **THEN** the workflow pushes versioned tags plus `:latest` to `ghcr.io` and publishes a GitHub Release for `v0.1.0`

### Requirement: Digest-bound provenance and SBOM attestations
Every container image pushed by the CD workflow SHALL receive build provenance and SBOM attestations referencing the immutable published image digest and pushed to the container registry.

#### Scenario: Published image digest includes provenance and SBOM attestations
- **WHEN** either `staging` or `production` pushes a container image to `ghcr.io`
- **THEN** the workflow generates an SBOM and posts both build provenance and SBOM attestations against the published `sha256` digest

### Requirement: Extensible deployment job boundary
The CD workflow SHALL isolate downstream runtime deployment into an extensible post-publish boundary so server deployment targets can be enabled later without modifying build, tagging, or attestation stages.

#### Scenario: Delivery pipeline completes cleanly with no deployment host configured
- **WHEN** no external deployment host or SSH secret is configured during initial project setup
- **THEN** image publication, attestation, and release stages still succeed without failing on missing deployment targets
