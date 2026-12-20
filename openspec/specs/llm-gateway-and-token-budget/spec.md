# llm-gateway-and-token-budget Specification

## Purpose

TBD - created by archiving change db-semantic-and-llm-foundation. Update after archive.

## Requirements

### Requirement: Four-Role OpenAI-Compatible Configuration with Single-Default Fallback
`LlmSettings` MUST support a single default OpenAI-compatible configuration (`base_url`, `api_key`, `model`) applied to `REASONING`, `FAST`, and `JUDGE`, plus per-role overrides. The `EMBED` role MUST remain opt-in (`is_embed_configured == False` unless an explicit embed model is configured) so chat models are never sent to embedding endpoints.

#### Scenario: Single default config resolves chat roles while leaving Embed opt-in
- **WHEN** only default `DATAPILOT_LLM_BASE_URL`, `DATAPILOT_LLM_API_KEY`, and `DATAPILOT_LLM_MODEL` are configured
- **THEN** `REASONING`, `FAST`, and `JUDGE` resolve to the default endpoint and model while `is_embed_configured` returns `False`

#### Scenario: Per-role override takes precedence over default
- **WHEN** role-specific variables (e.g. `DATAPILOT_LLM_JUDGE_MODEL` or `DATAPILOT_LLM_EMBED_MODEL`) are configured
- **THEN** only that role uses the overridden endpoint/model/key while other roles keep defaults

### Requirement: Resilient Async Model Router
`LlmRouter` MUST route chat completions and embeddings through `AsyncOpenAI`, retry transient rate-limit/timeout/5xx errors with exponential backoff via `tenacity`, classify non-retryable auth/config failures cleanly, and redact API keys from string representations and error logs.

#### Scenario: Transient error retries and succeeds
- **WHEN** an upstream chat call raises a transient rate-limit or timeout error on attempt 1 and succeeds on attempt 2
- **THEN** `LlmRouter.chat()` retries automatically and returns the structured `ChatCompletionResult` with token usage

#### Scenario: Unconfigured Embed degrades cleanly
- **WHEN** `embed_if_configured()` is called while `is_embed_configured` is `False`
- **THEN** it returns `None` without issuing any HTTP request

### Requirement: Accurate Token Counting and Context Budget Evaluation
`TokenCounter` MUST use `tiktoken` (not `len(text) / 4`) to count text and chat message tokens accurately for mixed Chinese/English content and evaluate context window folding thresholds while preserving protected semantic buckets.

#### Scenario: Context budget triggers folding at 60 percent utilization
- **WHEN** protected tokens plus history tokens exceed 60 percent of `max_context_tokens`
- **THEN** `check_context_budget()` reports `should_fold == True` and calculates the remaining token headroom for history without trimming protected semantic tokens
