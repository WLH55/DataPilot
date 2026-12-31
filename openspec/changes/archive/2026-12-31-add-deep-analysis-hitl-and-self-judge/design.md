# Design

## Context

See `proposal.md` for motivation and scope. DataPilot already provides:
- `ExecutionMode = Literal["fast", "deep"]` in `src/datapilot/agent/policy.py` and `mode == "deep"` guidance in `src/datapilot/agent/prompts.py`.
- `SessionStatus = Literal["active", "waiting_user", "completed", "failed"]` in `src/datapilot/core/contracts.py` and `agent_sessions.status` check constraint in `src/datapilot/db/tables.py`.
- `ModelRouter` with optional `DATAPILOT_LLM_JUDGE_*` role fallback and built-in 3-attempt exponential backoff retries in `src/datapilot/llm/chat.py`.
- Immutable `messages[0]` Prompt Cache protection via trailing `build_turn_context_message()` in `src/datapilot/agent/budget.py` and `src/datapilot/agent/runner.py`.
- Full-snapshot PostgreSQL report freezing (`rev_0007`) and the interactive Web workbench in `web/src/pages/WorkbenchPage.tsx`.

Constraints:
- `src/datapilot/core/` must remain strictly within its zero-framework import whitelist (`tests/unit/test_architecture_boundaries.py`).
- `src/datapilot/agent/` must not import DB, warehouse drivers, DuckDB/PyArrow, or FastAPI.
- The 44-case `dev_tuning` / `heldout_golden` benchmark (`src/datapilot/evals/runner.py`) must remain 100% isolated (`mode="fast", enable_visualization=False`, `broke == 0`).

## Goals / Non-Goals

**Goals:**
- Deliver `DeepPolicy` (`max_steps=25`, `max_sql_retries=5`) cleanly on top of the existing async `AgentRunner` without breaking single-session `fast <-> deep` switching or Prompt Cache prefix stability.
- Deliver restart-proof long-term HITL pause/resume (`ask_user` / `waiting_user` / `cancel-ask`) with at most 1 pause per turn and clean `tool_call_id` protocol closure.
- Deliver a fresh-context Function Calling `Self-Judge` (`submit_judge_verdict`) that audits semantic/logical correctness against a compact 4-part evidence dossier, supports 1-round (<=5 steps) `high`-severity revision (including SQL + chart replacement), and fails open on exhausted errors.
- Simplify the Web workbench to `[极速问数 | 深度分析]` with autonomous AI visualization and zero pollution of Historical Reports from single-value `fast` queries.

**Non-Goals:**
- Preference memory (`propose_memory`), business event calendar (`Events`), standalone compliance audit tables, frontend thumbs-down feedback loop, `skills/` library, automatic `IntentRouter`, and automated L3 LLM-as-Judge eval datasets.

## Decisions

### Decision 1: Orthogonal Backend `mode` + `enable_visualization`, Simplified Dual-Mode Frontend, and Mode-Aware Table Fallback
- **Choice**: Keep `mode: ExecutionMode = "fast"` and `enable_visualization: bool = False` as orthogonal parameters on `AgentRunner.run(...)` (with `AgentAskRequest` defaulting `mode="fast"` and `enable_visualization=True` for interactive API/workbench calls, while `evals/runner.py` explicitly passes `mode="fast", enable_visualization=False`). Remove the 「生成可视化报告」 checkbox from `WorkbenchPage.tsx`, leaving only `[极速问数 | 深度分析]`.
- **Table Fallback Split**: When `mode="fast"`, **do not** force-wrap non-empty leaf objects into a fallback `table` `ReportBlock` if the model chose not to call `render_report_block`; only emit/freeze `report_blocks` when the model calls `render_report_block` (or the user clicks the bubble's one-click convert-to-report button, which explicitly requests visual output). When `mode="deep"`, retain fallback `table` wrapping if a deep turn yields non-empty leaf objects but hits a hard brake before calling `render_report_block`.
- **Prompt Cache Preservation**: Keep `messages[0]` immutable across the entire session lifecycle. Inject per-turn mode pacing (`deep` multi-step drill-down + `ask_user` availability), autonomous visualization restraint rules (do not visualize chitchat or single-value answers), and active `DataObject` manifest inside `build_turn_context_message()` in `src/datapilot/agent/budget.py`.
- **Rationale / Alternatives**: A 3-way mutually exclusive switch (`Fast / Visual / Deep`) conflated analysis depth with output format; keeping two checkboxes added daily UX friction. Autonomous visualization with fast-mode fallback removal gives single-click UX while preventing single-value queries from flooding Historical Reports.

### Decision 2: `DeepPolicy` Limits and Reuse of Hard-Brake Engine
- **Choice**: Extend `FastPolicy` (aliased as `HarnessPolicy` for clarity while preserving `FastPolicy` export) with optional `max_judge_revisions: int = 1` and `max_judge_revision_steps: int = 5`, and define `DeepPolicy` factory/default (`mode="deep"`, `max_steps=25`, `max_sql_retries=5`, keeping `max_consecutive_invalid_args=3`, `max_duplicate_tool_calls=2`, `max_tool_errors=5`, `max_grounding_retries=1`). Fast mode with `enable_visualization=True` continues to expand `max_steps` from `12` to `14`.
- **Rationale**: Zero duplication of `check_hard_brakes()`; higher `max_sql_retries=5` prevents multi-table deep drill-downs from tripping prematurely while preserving strict runaway stops.

### Decision 3: `ask_user` Tool, `rev_0008` `pending_ask`, Restart-Proof Resume, and Cancel-Ask
- **Choice**:
  - Mount `ASK_USER_TOOL_DEFINITION` (`question: str`, optional `outline: list[str]` <= 8 items, optional `options: list[str]` <= 6 items) exclusively when `mode == "deep"` AND `not resumed_from_ask` (deterministic 1-pause-per-turn cap).
  - Add Alembic migration `rev_0008_session_pending_ask_and_turn_judge_review.py` adding nullable JSONB columns `agent_sessions.pending_ask` and `agent_turns.judge_review` (both default `NULL`, 100% backward compatible with `rev_0007` rows).
  - **Pause Flow**: If the model calls `ask_user` (optionally alongside sibling read tools), execute non-`ask_user` siblings first, validate `ask_user` args, persist `state.status = "waiting_user"`, `state.pending_ask = PendingAsk(...)`, `state.pending_tool_call_id = tc.id`, and `state.pending_turn = None` via `session_store.save(state)`, emit `AgentEvent(kind="waiting_user", data={"pending_ask": ...})`, and return `AgentRunResult(status="waiting_user", pending_ask=...)` without appending a completed `agent_turns` row yet.
  - **Resume Flow**: When `runner.run(user_reply, session_id=sid, ...)` loads a session with `state.status == "waiting_user"` and `state.pending_ask is not None`, call `reconcile_dangling_tool_calls(state.messages, exempt_tool_call_ids=frozenset({pending_ask.tool_call_id}))` so the legitimate paused `ask_user` call is preserved while any real crash-orphaned siblings are repaired. Append `ChatMessage(role="tool", tool_call_id=pending_ask.tool_call_id, name="ask_user", content=json.dumps({"status": "answered", "user_reply": user_reply}))`, restore `mode = pending_ask.mode` and `turn_question = pending_ask.turn_question` (for the final `SessionTurnRecord`), clear `pending_ask`, set `status = "active"`, omit `ask_user` from `active_tools`, and resume the `while` loop seamlessly.
  - **Cancel Flow**: Add `AgentRunner.cancel_pending_ask(session_id, actor=...)` and `POST /api/v1/agent/sessions/{session_id}/cancel-ask` which reconciles `pending_ask.tool_call_id` into a synthetic `status="interrupted"` tool receipt (`"用户取消了本次深度分析大纲确认"`), clears `pending_ask`, resets `status = "active"`, and persists with optimistic locking.
- **Rationale / Alternatives**: Storing `pending_ask` explicitly on `agent_sessions` lets `GET /api/v1/agent/sessions/{sid}` render the confirmation card immediately after any page reload or server restart without parsing raw `working_messages`, and avoids conflicting with crash recovery in `reconcile_dangling_tool_calls()`.

### Decision 4: Fresh-Context Function Calling `Self-Judge` (`submit_judge_verdict`) and 1-Round (<=5 Steps) Revision
- **Choice**:
  - Add optional `tool_choice: Literal["auto", "none", "required"] | Mapping[str, Any] | None = None` to `ChatClient.complete()`, `OpenAIChatClient.complete()`, and `ModelRouter.complete()` in `src/datapilot/llm/chat.py`.
  - Create `src/datapilot/agent/judge.py` defining the Pydantic-validated virtual tool `submit_judge_verdict(verdict: "pass" | "revise", summary: str, issues: list[{category, severity: "high" | "medium", finding, suggestion}])`.
  - **When Triggered**: Exclusively in `mode == "deep"`, after a non-empty draft answer clears 0-Token grounding (without `hard_block` fallback) and at least one query/semantic tool was executed (pure chitchat skips judge).
  - **Restart-Proof Compact 4-Part Evidence Dossier**: Built from (1) original question + `reference_date` + any `ask_user` reply; (2) compact deduplicated semantic evidence (official metric formulas/additivity, business rules, table watermarks) extracted from current-turn `retrieve_context`/`expand_table` tool receipts in `working_messages` (surviving `waiting_user` restarts without extra DB tables because Level-1 pruning protects latest `retrieve_context`/`expand_table` outputs); (3) materialized/leaf `DataObject` SQL, green/yellow lane, column display metadata, row count, truncation flag, and top-40 preview rows; and (4) draft answer text + serialized `report_blocks`. Main-loop intermediate reasoning and failed retries are excluded to eliminate confirmation bias.
  - **Retry & Vendor Compatibility**: `ModelRouter.complete("judge", ...)` provides the standard 3 exponential-backoff retries on timeout/429/5xx. Force Function Calling with `tool_choice={"type": "function", "function": {"name": "submit_judge_verdict"}}`; if an upstream proxy returns HTTP 400 rejecting object-form `tool_choice`, automatically fall back to `tool_choice="required"` (then `"auto"`). If the judge omits the tool call or returns Pydantic-invalid arguments, run 1 format-correction retry; if retries are exhausted, fail open with `JudgeReview(status="degraded", error_message=...)` while preserving the 0-Token-grounded report.
  - **Tiered Verdict Handling & Clean Chart Replacement**:
    - `pass` (0 issues) -> emit `judge_result`, persist `JudgeReview(status="pass")`, deliver.
    - `medium`-only issues -> emit `judge_result`, persist `JudgeReview(status="caveat_only")`, deliver immediately with caveat banner (no extra latency).
    - `>= 1` `high` issue (and `judge_revisions_used == 0`) -> emit `judge_result`, inject a synthetic judge-revision feedback message (prefixed so `_is_real_user_turn()` skips it during Level-2 compression), grant a bounded revision window of **at most 5 main-loop steps** (`revision_step_cap = counters.steps + policy.max_judge_revision_steps`), disable `ask_user`, and re-enter the main loop. If the model calls `render_report_block` during revision, **replace** the pre-revision draft `report_blocks` so stale charts never mix with corrected charts. After revision emits final text, re-run 0-Token grounding and deliver with `JudgeReview(status="revise", revised=True, revision_steps=...)` (no second judge call).
- **Rationale / Alternatives**: Function Calling avoids brittle Markdown/JSON regex stripping across vendors; capping revision at 1 round / <=5 steps fixes real SQL filter omissions (re-query + optional DuckDB + re-chart + rewrite = 3–4 steps + 1–2 SQL self-heal buffer) while guaranteeing bounded latency and cost.

## Risks / Trade-offs

- **[Risk] Vendor proxy rejects object-form `tool_choice` or omits `submit_judge_verdict`** -> Mitigation: automatic fallback from object `tool_choice` to `"required"`/`"auto"`, 1 Pydantic format-correction retry, and fail-open `JudgeReview(status="degraded")` so deep reports are never discarded.
- **[Risk] Autonomous visualization in `fast` mode causes over-charting on simple single-value questions** -> Mitigation: explicit restraint prompt in `build_turn_context_message()` ("single-value / chitchat / refusals must not call `render_report_block`") + removal of forced table fallback in `fast` mode + unit tests verifying `evals/runner.py` keeps `enable_visualization=False`.
- **[Risk] Stale pre-revision charts remain attached if the model revises SQL during `Self-Judge` rework** -> Mitigation: `AgentToolExecutor` supports replacing turn `report_blocks` on revision submission, and `_build_frozen_objects()` deduplicates exclusively from final `report_blocks`.
- **[Risk] Spec C (`add-visualization-workbench-and-sse-stream`) is still unarchived in `openspec/changes/`** -> Mitigation: Spec D's delta headers match Spec C's exact requirement names; archive Spec C via `/opsx-archive` before archiving Spec D.

## Migration Plan

1. Archive completed Spec C (`add-visualization-workbench-and-sse-stream`) before archiving Spec D.
2. Run Alembic `upgrade head` (`rev_0008_session_pending_ask_and_turn_judge_review.py`), which adds two nullable JSONB columns (`agent_sessions.pending_ask`, `agent_turns.judge_review`) with zero data backfill and full backward compatibility; `downgrade -1` cleanly drops both columns.
3. Rollback is non-destructive: reverting code leaves existing `agent_sessions` and `agent_turns` readable.
