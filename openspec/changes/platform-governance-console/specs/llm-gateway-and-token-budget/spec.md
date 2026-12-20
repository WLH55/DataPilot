# Spec Delta

## ADDED Requirements

### Requirement: Database-Backed Four-Role Model Configuration and Runtime Hot Reload
The system SHALL store unified LLM and Embedding endpoint configurations in PostgreSQL `llm_model_configs` (supporting a `default` fallback slot plus per-role overrides for `reasoning`, `fast`, `judge`, and opt-in `embed`), encrypting every API key via `CredentialCipher` before persistence, resolving effective settings with PostgreSQL-over-`.env` precedence, and hot-reloading the live `LlmRouter` on save without restarting the server.

#### Scenario: Saving model config encrypts API keys and hot-reloads LlmRouter immediately
- **WHEN** a platform super-admin calls `PUT /api/v1/admin/models` with a default provider (`base_url`, `api_key`, `model`) and an explicit `embed` role override (`enabled=true`, `base_url`, `api_key`, `model`)
- **THEN** the backend encrypts each non-empty `api_key` using `CredentialCipher` (preserving existing encrypted keys when `api_key` is omitted on edit), persists rows to `llm_model_configs`, hot-swaps the active `LlmSettings` inside `LlmRouter` (closing superseded HTTP clients cleanly), and returns masked summaries (`has_api_key=true`, `api_key_preview`) with zero plaintext key leakage

#### Scenario: Unconfigured PG roles fall back cleanly to environment settings
- **WHEN** `llm_model_configs` has no active override for `fast` or `judge`
- **THEN** effective resolution falls back first to the PG `default` slot and then to `.env` (`DATAPILOT_LLM_*`) settings, while `embed` remains disabled unless explicitly enabled with a model in PG or `.env`

#### Scenario: Connectivity probe verifies any role endpoint before or after saving
- **WHEN** a super-admin calls `POST /api/v1/admin/models/test` for `reasoning`, `fast`, `judge`, or `embed`
- **THEN** the backend executes a minimal real completion or single-text embedding probe against the candidate/saved endpoint and returns `{ok, role, model, latency_ms, dimensions, message}` with all API keys redacted on error

#### Scenario: Changing the active embed model signals index rebuild requirement
- **WHEN** a super-admin saves a new `embed` model name that differs from existing rows in `semantic_embeddings`
- **THEN** the API response includes `embed_rebuild_recommended=true` along with the active model name so the UI prompts the admin to trigger one-click vector index rebuild
