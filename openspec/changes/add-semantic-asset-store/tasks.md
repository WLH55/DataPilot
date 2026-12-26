# Tasks

> 分两次提交以控制审查体积：第 1–2 组为离线可测部分（`risk:green/yellow`），第 3–5 组为存储层、迁移与 CI（`risk:red`）。

## 1. 依赖与资产契约

- [ ] 1.1 在 `pyproject.toml` 添加运行时依赖 `pydantic`、`sqlalchemy`、`psycopg[binary,pool]`、`alembic` 与开发依赖 `pytest-asyncio`，更新 `uv.lock`；验证 `uv sync --locked` 成功
- [ ] 1.2 实现 `src/datapilot/semantic/assets.py`：8 种资产模型（按 design D4 字段清单）、`AssetType` 枚举、指标 `kind` 判别联合、`table_ref` 与 `asset_key` 计算（D3）；验证 `uv run mypy` 通过
- [ ] 1.3 编写 `tests/unit/test_semantic_assets.py`：覆盖合法保存、未定义字段拒绝、单表指标 `routes` 为空拒绝、代号格式校验、各类型 `asset_key`（含关联边复合列）；验证 `uv run pytest tests/unit/test_semantic_assets.py` 通过

## 2. 发布打包纯函数

- [ ] 2.1 实现 `src/datapilot/semantic/release.py`：输入模块与候选资产，按 D5 规则输出发布包；模块缺失/停用、绑定表缺失/停用时抛错并列出问题项；验证 `uv run mypy` 通过
- [ ] 2.2 编写 `tests/unit/test_semantic_release.py`：覆盖跨模块资产与跨模块关联边排除、作用域为他模块的关联边排除、停用资产排除、缺表报错列表、同输入两次打包结果完全一致；验证该测试文件通过并运行 `uv run python scripts/verify.py` 全绿

## 3. PG 表定义与迁移

- [ ] 3.1 实现 `src/datapilot/db/tables.py`：按 D2 定义 3 张表、唯一约束、外键与索引；验证 `uv run mypy` 通过
- [ ] 3.2 新增根目录 `alembic.ini` 与 `src/datapilot/db/migrations/`（`env.py` 读 `DATAPILOT_DATABASE_URL`，首个迁移手写 `op.create_table`）；验证对本地 PG 执行 `uv run alembic upgrade head` 与 `downgrade base` 均成功
- [ ] 3.3 新增 `deploy/docker-compose.yml`（`pgvector/pgvector:pg17`、`trust`、仅绑 `127.0.0.1:5432`）；验证 `docker compose -f deploy/docker-compose.yml up -d` 后 `pg_isready` 返回成功

## 4. 异步存储层

- [ ] 4.1 新增 `tests/conftest.py` PG fixture（D8）：读 `DATAPILOT_TEST_DATABASE_URL`，未设置时本地跳过、`GITHUB_ACTIONS=true` 时失败；会话级 `alembic upgrade head`，用例级 `TRUNCATE`；验证无库时本地运行显示 skipped
- [ ] 4.2 实现 `src/datapilot/semantic/store.py` 编辑区操作：按身份证 upsert（重新保存即恢复启用）、读取、按类型 + 模块/表筛选列出（默认不含停用）、停用，均记录操作人与时间；补充 `tests/unit/test_semantic_store.py` 对应用例（修改中文名仍是同一条、同表不同关联列为两条边、停用后默认列表不可见、重新保存恢复）并在本地 PG 下通过
- [ ] 4.3 实现发布与回滚（D6）：发布在单事务内打包、写快照、切指针，捕获唯一约束冲突抛 `PublishError`；回滚校验版本存在后切指针；读生效包（未发布返回 None）与发布历史（倒序、含是否生效、不含正文）；补充用例覆盖首次发布 v1、编辑不影响生效包、再次发布 v2 且 v1 不变、发布失败不留快照、并发发布只成功一个、回滚到 v2、回滚到不存在版本失败、发布人记录，并在本地 PG 下通过

## 5. CI 接入

- [ ] 5.1 修改 `.github/workflows/ci.yml` 的 `quality` 任务：增加 `services.postgres`（`pgvector/pgvector:pg17`、`POSTGRES_HOST_AUTH_METHOD=trust`、`pg_isready` 健康检查）并在测试步骤注入 `DATAPILOT_TEST_DATABASE_URL`；验证 actionlint 通过且推送后 CI 中存储测试显示为 passed 而非 skipped
- [ ] 5.2 运行 `uv run python scripts/verify.py` 全绿；因触及 `risk:red`，按 AGENTS.md 拉起独立子 Agent 仅审发布/回滚的业务语义与事务边界，处理其结论

## Workflow follow-up

- 人工审核通过后执行 `/opsx-archive` 归档本 change，并确认 `openspec/specs/semantic-asset-store/spec.md` 已生成。
