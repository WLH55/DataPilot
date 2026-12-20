## REMOVED Requirements

### Requirement: 权限与语义版本绑定的 SQL 缓存门禁
**Reason**: `validate_cached_sql` 在运行时没有任何调用方（`agent/tools.py` 从未传入 `cached_entry`），ADR-05 也把 SQL 缓存列为 Phase 2，现在属于死代码。
**Migration**: 无；以后真要做 SQL 缓存时，在新 change 中连同缓存读写一起设计。
