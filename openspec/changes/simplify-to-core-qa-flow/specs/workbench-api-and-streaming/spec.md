## ADDED Requirements

### Requirement: SSE Streaming Chat Endpoint
`POST /api/v1/chat/stream` SHALL require an active session cookie and CSRF token, resolve `UserContext` in real time, create or verify ownership of the chat session, load the last N turns of that session from `chat_turns` as history, and stream `AgentEvent` objects as SSE until `turn_saved` or `error`. There MUST be no resume endpoint and no interrupt events.

#### Scenario: Question on another user's session is rejected
- **WHEN** a user posts a question with a `session_id` owned by a different user
- **THEN** the endpoint returns HTTP 404 and no agent turn starts

#### Scenario: Follow-up question sees prior turns
- **WHEN** a user asks a follow-up question in an existing session
- **THEN** the agent request includes the previous question/answer pairs of that session as history

### Requirement: Automatic Persistence of Sessions and Turns
After each turn the API SHALL persist one `chat_turns` row containing the question, final report text, SQL transparency entries, chart blocks, produced `obj_id` list, token usage, and status, and SHALL expose session list, session detail, and delete endpoints scoped to the owner.

#### Scenario: Reloaded session restores charts from stored chart blocks
- **WHEN** a user reopens a past session
- **THEN** the session detail returns each turn's report text and chart blocks so the frontend can re-render them

### Requirement: Owner-Verified Object Data Access
`GET /api/v1/objects/{obj_id}/rows` SHALL return rows from the object's Parquet file only when the object belongs to one of the caller's sessions, re-applying PII masking for the caller. When the Parquet file no longer exists, it MUST return HTTP 410 with a message asking the user to re-run the question.

#### Scenario: Expired Parquet returns 410
- **WHEN** the owner requests rows for an object whose Parquet file has been cleaned up
- **THEN** the endpoint returns HTTP 410 with error code `OBJECT_EXPIRED`

## REMOVED Requirements

### Requirement: SSE Streaming Chat and HITL Resume Endpoints
**Reason**: HITL interrupts are removed.
**Migration**: Replaced by "SSE Streaming Chat Endpoint"; `POST /api/v1/chat/resume/stream` and `pending_interrupt_json` are removed.

### Requirement: Automatic Persistence of Sessions, Historical Reports, Provenance, and Frozen Snapshots
**Reason**: The report list, number provenance persistence, and frozen snapshots are not needed by the main flow.
**Migration**: Replaced by "Automatic Persistence of Sessions and Turns".

### Requirement: Owner-Verified Object Data Access with Transparent Parquet-to-Snapshot Fallback
**Reason**: Frozen snapshots are removed.
**Migration**: Replaced by "Owner-Verified Object Data Access" (HTTP 410 when Parquet is gone).

### Requirement: Explicit Preference Management Endpoints
**Reason**: Preference memory is removed.
**Migration**: None.
