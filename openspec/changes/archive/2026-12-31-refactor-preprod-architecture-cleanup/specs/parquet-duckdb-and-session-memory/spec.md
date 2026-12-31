# Spec Delta

## MODIFIED Requirements

### Requirement: Immutable Zstd Parquet storage, path safety, and deterministic invalidation
系统 SHALL 提供可插拔 `ParquetStore` 协议与本地目录实现（`DATAPILOT_PARQUET_DIR/<session_id>/<obj_id>.parquet`），以原子 `.tmp` 重命名写入不可变 Zstd Parquet 并强校验 `(session_id, obj_id)` 防目录穿越。TTL 默认 `24` 小时（`DATAPILOT_PARQUET_TTL_HOURS`），支持启动/写入惰性清盘与巡检/CLI 清理；超 TTL、跨 `Asia/Shanghai` 自然日或任一底表 `watermark_date` 变化时，MUST 直接判失效并清理，不保留 `[STALE]` 软状态，也不保留未被主流程调用的孤立清理辅助函数。

#### Scenario: Atomic write isolates sessions and prevents path traversal
- **WHEN** 同一会话先后产出 `obj_1` 与 `obj_2`，或请求读取含 `../` 的非法 `session_id` / `obj_id`
- **THEN** 合法结果分别落盘为独立不可变 `<session_id>/obj_1.parquet` 与 `obj_2.parquet`，非法路径标识符被直接拒绝而不访问磁盘

#### Scenario: TTL expiry, natural-day rollover, or watermark advance invalidates Parquet directly
- **WHEN** 历史 `obj_1` 超过 TTL、跨越 `Asia/Shanghai` 自然日，或其引用底表最新的 `warehouse_table_states.watermark_date` 与落盘快照不一致
- **THEN** 系统将其直接标记为失效并清理物理文件，禁止下游 `run_duckdb_sql` 复用，并引导按需重查最新数仓

### Requirement: PostgreSQL 3-table SessionStore, optimistic locking, and multi-turn security
系统 SHALL 基于既有增量 Alembic 迁移（`rev_0006`–`rev_0008`，SQLAlchemy 2.0 Core）维护 `agent_sessions`、`agent_turns` 与 `agent_data_objects` 三表及 `JSONB(none_as_null=True)` 可空列，并在 `src/datapilot/memory/` 实现每轮结束原子存盘的 `PgSessionStore`（带 `version` 乐观锁防并发覆盖，不保留未接线孤岛方法 `list_expired_objects` / `mark_objects_invalidated`，不保留面向开发期旧列的防御性 `.get()` 兜底）。零依赖内存版 `InMemorySessionStore` MUST 独立拆出至 `src/datapilot/agent/memory_store.py` 且不引入 `sqlalchemy`/`datapilot.db` 依赖。续聊时 MUST 校验 `actor` 归属、从 `(domain_code, visible_table_refs)` 按最新语义发布包与当前权限实时重建 `GuardrailContext`、按 `AccessScope` SHA-256 指纹严格匹配历史 Parquet、按历史最大序号递增 `obj_id`，并在 0-Token 自纠成功后清理失败草稿与纠错提示。

#### Scenario: Multi-turn resume restores visibility whitelist and monotonic obj_id without losing raw turns
- **WHEN** 第 1 轮查出 `obj_1`、`obj_2` 后，同一 `actor` 携带相同 `session_id` 发起第 2 轮追问并产出新对象
- **THEN** 第 2 轮自动恢复已看过的表视野白名单、新对象编号为 `obj_3`、`agent_turns` 完整保留两轮原始问答记录，且历史有效 `obj_1`/`obj_2` 可供 DuckDB 复用

#### Scenario: Actor mismatch, privilege drift, and concurrent overwrites are rejected safely
- **WHEN** 不同 `actor` 访问他人 `session_id`，或同一用户第 2 轮 `AccessScope` 权限收窄，或历史对象缺失 `access_scope_hash`，或两个并发请求携带相同旧 `version` 保存同一会话
- **THEN** 跨人访问被拒绝，权限指纹缺失或不一致时 `AgentRunner` 与 `DuckDbExecutor` 均默认拒绝复用旧 Parquet（返回 `duckdb_access_scope_mismatch`）并提示重查，并发写冲突被乐观锁拦截返回 `409 Conflict`

### Requirement: Level-2 ~80% Fast rolling context summarization
当第 1 级（~60%）旧工具输出折叠后上下文估算仍达到或超过有效上限的 `80%` 时，系统 MUST 触发第 2 级摘要压缩：死保 `[0]` 系统消息、尾部最近 2 个完整用户回合（绝不拆散 `assistant(tool_calls)` 与 `role="tool"` 配对），仅将中间已完结老回合及旧摘要交给 `ModelRouter.complete("fast", temperature=0.0)`（不设会截断思考模型的小 `max_tokens` 上限，不保留无用的 `active_objects` / `scope_drifted` 死参数）按 5 段禁编造模板滚动压缩。压缩仅作用于工作窗口，不改写 `agent_turns`；若 `Fast` 模型报错或超时，MUST 记日志并安全跳过。

#### Scenario: Level-2 compression preserves recent turns, tool pairs, active objects, and lossless turns table
- **WHEN** 多轮会话在第 1 级折叠后仍达 80% 有效上下文上限
- **THEN** 早期已完结回合被压成 1 条结构化滚动摘要，尾部最近 2 轮完整对话与 `agent_turns` 无损原文保持完整，活跃 `DataObject` 清单由尾部轮次上下文实时注入，且 `maybe_compress_context_level2` 不含未使用的死参数

#### Scenario: Fast summarizer failure fails open without breaking the user turn
- **WHEN** 触发第 2 级压缩时 `fast` 模型调用超时或返回异常
- **THEN** 系统记录告警并跳过本轮摘要压缩，继续使用第 1 级折叠后的工作窗口完成当前问数
