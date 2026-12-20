# workbench-api-and-streaming Specification

## Purpose

TBD - created by archiving change api-and-web-workbench. Update after archive.

## Requirements

### Requirement: SSE Streaming Chat and HITL Resume Endpoints
The system SHALL expose `POST /api/v1/chat/stream` and `POST /api/v1/chat/resume/stream` returning Server-Sent Events (`text/event-stream`) that stream `AgentOrchestrator.run_stream` / `resume_stream` lifecycle events in real time for the authenticated active user.

#### Scenario: Fast or Deep chat turn streams lifecycle events and persists completed turn
- **WHEN** an active user posts a question and mode (`auto`, `fast`, or `deep`) to `POST /api/v1/chat/stream`
- **THEN** the server emits `session_ready`, real-time `AgentEvent` messages (`mode_selected`, `step_started`, `tool_called`, `sql_executed`, `chart_block`, `verification_status`, `final_report`), and a concluding `turn_saved` event containing persisted `turn_id`, `is_report`, and grounded `provenance`
- **AND** `final_report` prose is never streamed prior to post-execution 0-Token verification

#### Scenario: Deep outline or ask_user interrupt persists pending state and resumes via SSE
- **WHEN** a Deep turn pauses at `outline_interrupt` or `ask_user_interrupt`
- **THEN** the server streams the interrupt event and persists `pending_interrupt_json` on `chat_sessions` with `status="interrupted"`
- **AND** posting the user's decision (`approve`, `revise`, `cancel`, or `AskUserDecision`) to `POST /api/v1/chat/resume/stream` resumes the checkpointed LangGraph thread, clears `pending_interrupt_json` on completion, and streams the final verified report

### Requirement: Automatic Persistence of Sessions, Historical Reports, Provenance, and Frozen Snapshots
The system SHALL automatically persist every session in `chat_sessions` and every completed turn in `chat_turns`, capturing verified report Markdown, `ChartBlockPayload` specs, SQL transparency events, 0-Token number provenance mappings, and bounded frozen chart data snapshots (at most 2,000 rows per object, 200 chars per cell).

#### Scenario: Report turn is automatically indexed in My Reports with frozen chart snapshots
- **WHEN** a turn completes with one or more charts or in `deep` mode
- **THEN** the persisted `chat_turns` record sets `is_report=true`, stores `chart_blocks_json`, `sql_events_json`, `provenance_json`, and `chart_snapshots_json` (up to 2,000 rows per chart `obj_id`)
- **AND** `GET /api/v1/reports` returns the saved report for the owning user ordered newest-first

### Requirement: Owner-Verified Object Data Access with Transparent Parquet-to-Snapshot Fallback
The system SHALL expose `GET /api/v1/objects/{obj_id}/rows` enforcing strict user ownership, serving paginated rows from live Parquet when active and unexpired, and transparently falling back to persisted frozen chart snapshots when Parquet has expired or been cleaned up.

#### Scenario: Live Parquet serves unexpired object rows
- **WHEN** the owning user requests `GET /api/v1/objects/{obj_id}/rows` while the Parquet file exists and `expires_at > now`
- **THEN** the response returns paginated columns and rows with `is_snapshot=false`

#### Scenario: Expired Parquet seamlessly falls back to saved report snapshot
- **WHEN** the owning user opens a historical report after the 24-hour Parquet TTL has expired and requests `GET /api/v1/objects/{obj_id}/rows?turn_id=<turn_id>`
- **THEN** the response succeeds with HTTP 200 serving the saved snapshot rows with `is_snapshot=true`, `snapshot_created_at`, and `truncated` metadata instead of failing

#### Scenario: Cross-user access to sessions, reports, objects, or preferences is blocked
- **WHEN** user B requests a `session_id`, `turn_id`, `obj_id`, or `preference_id` owned by user A
- **THEN** the system rejects the request with HTTP 404 or HTTP 403 and leaks zero data

### Requirement: Explicit Preference Management Endpoints
The system SHALL expose `GET /api/v1/preferences`, `POST /api/v1/preferences/{id}/confirm`, `POST /api/v1/preferences/{id}/deactivate`, and `DELETE /api/v1/preferences/{id}` scoped strictly to the authenticated user's own preferences (plus read-only visibility of inherited active department preferences).

#### Scenario: User confirms a proposed preference and later toggles or deletes it
- **WHEN** an active user confirms a `proposed` preference returned during chat
- **THEN** `POST /api/v1/preferences/{id}/confirm` activates the preference via `PreferenceManager.confirm` (superseding any conflicting active key)
- **AND** `POST /api/v1/preferences/{id}/deactivate` or `DELETE /api/v1/preferences/{id}` immediately removes it from future prompt context
