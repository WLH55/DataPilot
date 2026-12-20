## ADDED Requirements

### Requirement: Reusable Encrypted Model Profile Registry and Role Binding
The system SHALL maintain a PostgreSQL model profile pool (`llm_model_profiles`) storing reusable, encrypted endpoint definitions (`name`, `model_type` in `chat | embedding`, `base_url`, `encrypted_api_key`, `model`, `timeout_sec`, `max_retries`, `description`) and link role slots in `llm_model_configs` to profiles via nullable `profile_id` (`ON DELETE SET NULL`), while preserving backward compatibility with legacy inline overrides and `.env` fallback.

#### Scenario: Super-admin creates, lists, edits, and tests model profiles without leaking secrets
- **WHEN** a platform super-admin creates or updates a model profile via `POST /api/v1/admin/models/profiles` or `PUT /api/v1/admin/models/profiles/{profile_id}`
- **THEN** the system encrypts non-empty `api_key` values using `CredentialCipher` (preserving existing ciphertext when omitted on edit), persists the profile in `llm_model_profiles`, never returns plaintext or ciphertext secrets in API responses (exposing only `has_api_key`, `api_key_preview`, and `bound_roles`), and supports live probing via `POST /api/v1/admin/models/profiles/{profile_id}/test` and candidate probing via `POST /api/v1/admin/models/test`

#### Scenario: Deleting a profile currently bound to an active role is blocked
- **WHEN** a platform super-admin calls `DELETE /api/v1/admin/models/profiles/{profile_id}` while one or more slots in `llm_model_configs` reference that `profile_id`
- **THEN** the system rejects the deletion with HTTP 409 and error code `MODEL_PROFILE_IN_USE`, listing the bound role keys so the admin rebinds them first

#### Scenario: Role binding enforces chat vs embedding model type compatibility and hot-reloads immediately
- **WHEN** a platform super-admin submits `PUT /api/v1/admin/models` binding a role slot to a `profile_id`
- **THEN** the system permits `chat` profiles ONLY on `default`, `reasoning`, `fast`, and `judge`, and `embedding` profiles ONLY on `embed`; any mismatch MUST fail with HTTP 422 and error code `INVALID_MODEL_TYPE_FOR_ROLE`
- **AND** valid bindings resolve into effective `LlmSettings` and hot-swap `LlmRouter` immediately without restarting FastAPI

#### Scenario: Legacy inline slot overrides and env defaults continue to resolve seamlessly
- **WHEN** a role slot in `llm_model_configs` has `profile_id = NULL`
- **THEN** resolution falls back in order to legacy inline columns on that slot, the `default` slot's bound profile or inline values, and finally `.env` (`DATAPILOT_LLM_*`) settings; `embed` remains disabled unless explicitly enabled

### Requirement: Model Pool Management UI with Browser Anti-Autofill Protection
The model governance panel SHALL render a two-tier interface consisting of a top reusable model pool (listing all configured profiles with `对话模型` / `向量模型` badges, bound role chips, masked key preview, and `新增 / 编辑 / 测试连通 / 删除` actions) and a bottom 5-role binding selector (`default`, `reasoning`, `fast`, `judge`, `embed` with explicit opt-in toggle) restricted to type-compatible profiles.

#### Scenario: Browser password managers do not autofill login credentials into model forms
- **WHEN** an administrator opens `ModelsPanel` or the create/edit model profile modal in Chrome or Edge
- **THEN** model configuration forms and text inputs use `autoComplete="off"` and API key inputs use `autoComplete="new-password"` (plus focus-gated readOnly or non-credential input naming) so login email and password are NEVER injected into `model` or `api_key` fields
