# Spec Delta

## MODIFIED Requirements

### Requirement: PostgreSQL 3-table SessionStore, optimistic locking, and multi-turn security
系统 SHALL 通过 Alembic `rev_0006` / `rev_0007` / `rev_0008`（SQLAlchemy 2.0 Core）维护 `agent_sessions`、`agent_turns` 与 `agent_data_objects` 三张表（其中 `rev_0008` 为 `agent_sessions` 新增可空 JSONB 列 `pending_ask`，为 `agent_turns` 新增可空 JSONB 列 `judge_review`），并在 `src/datapilot/memory/` 实现每轮结束或进入 `waiting_user` 暂停时原子存盘的 `SessionStore`（带 `version` 乐观锁防并发覆盖）。续聊与恢复暂停时 MUST 校验 `actor` 归属、从 `(domain_code, visible_table_refs)` 按最新语义发布包与当前权限实时重建 `GuardrailContext`、按 `AccessScope` SHA-256 指纹禁止权限漂移复用旧 Parquet、按历史最大序号递增 `obj_id`，并在 0-Token 自纠成功后清理失败草稿与纠错提示；同时 `get_session_detail` MUST 返回当前 `pending_ask` 与每轮持久化的 `judge_review`。

#### Scenario: Multi-turn resume restores visibility whitelist and monotonic obj_id without losing raw turns
- **WHEN** 第 1 轮查出 `obj_1`、`obj_2` 后，同一 `actor` 携带相同 `session_id` 发起第 2 轮追问并产出新对象
- **THEN** 第 2 轮自动恢复已看过的表视野白名单、新对象编号为 `obj_3`、`agent_turns` 完整保留两轮原始问答记录，且历史有效 `obj_1`/`obj_2` 可供 DuckDB 复用

#### Scenario: Pending ask and judge review persist across restarts and remain backward compatible
- **WHEN** 深度会话因 `ask_user` 写入 `status="waiting_user"` 与 `pending_ask` 后重启服务再恢复完成并写入 `judge_review`，或读取 `rev_0008` 之前的历史会话记录
- **THEN** `load()` 与 `get_session_detail()` 完整还原 `pending_ask` 与 `judge_review`；旧记录无该两列值时自动回落为 `None` 不报错

#### Scenario: Actor mismatch, privilege drift, and concurrent overwrites are rejected safely
- **WHEN** 不同 `actor` 访问他人 `session_id`，或同一用户第 2 轮 `AccessScope` 权限收窄，或两个并发请求携带相同旧 `version` 保存同一会话
- **THEN** 跨人访问被拒绝，权限指纹不一致时禁止复用旧 Parquet 并提示重查，并发写冲突被乐观锁拦截返回 `409 Conflict`
