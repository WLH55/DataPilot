# Tasks

> 分两次提交以控制审查体积：第 1–2 组为纯离线逻辑（因 1.1 修改 `pyproject.toml`，按 `.github/risk-rules.json` 也会触发 `risk:red`），第 3–5 组为存储层、迁移与 CI（`risk:red`）。

## 1. 依赖与资产契约

- [x] 1.1 在 `pyproject.toml` 添加运行时依赖 `pydantic>=2.11`、`sqlalchemy[asyncio]`、`psycopg[binary,pool]`、`alembic`、`tzdata; sys_platform == "win32"` 与开发依赖 `pytest-asyncio`（在 `[tool.pytest.ini_options]` 配 `asyncio_mode = "auto"`），更新 `uv.lock`；验证 `uv sync --locked` 成功
- [x] 1.2 实现 `src/datapilot/semantic/assets.py`：8 种资产模型（按 design D4 字段清单，含 `table.synonyms`、`Route` 默认值、`composite` 至少 1 依赖、`zoneinfo` 校验时区、4 态 `join.cardinality`）、`AssetType` 枚举、指标 `kind` 判别联合、规范化 `table_ref` 与 `asset_key` 计算（含 `join` 复合列排序归一化，D3）以及读快照忽略未知旧字段辅助函数；验证 `uv run mypy` 通过
- [x] 1.3 编写 `tests/unit/test_semantic_assets.py`：覆盖合法保存、未定义字段拒绝、单表指标 `routes` 为空拒绝、复合指标无依赖拒绝、代号与 `table_ref` 格式校验、非法时区拒绝、必填文本空白拒绝、`domain.table_refs` 去重拒绝、各类型 `asset_key`（含关联边复合列顺序归一化且保留原序）、读历史快照忽略未知旧字段；验证 `uv run pytest tests/unit/test_semantic_assets.py` 通过

## 2. 发布打包纯函数

- [x] 2.1 实现 `src/datapilot/semantic/release.py`：输入模块与候选资产，按 D5 规则输出发布包；模块缺失/停用、绑定表缺失/停用时抛错并列出问题项；验证 `uv run mypy` 通过
- [x] 2.2 编写 `tests/unit/test_semantic_release.py`：覆盖跨模块资产与跨模块关联边排除、作用域为他模块的关联边排除、停用资产排除、缺表报错列表、同输入两次打包结果完全一致；验证该测试文件通过并运行 `uv run python scripts/verify.py` 全绿

## 3. PG 表定义与迁移

- [x] 3.1 实现 `src/datapilot/db/tables.py`：按 D2 定义 3 张表、唯一约束、外键、常规索引及 `join` 左右表两条局部表达式索引 `((content->>'left_table_ref')) WHERE asset_type = 'join'` 与 `((content->>'right_table_ref')) WHERE asset_type = 'join'`；验证 `uv run mypy` 通过
- [x] 3.2 新增根目录 `alembic.ini` 与 `src/datapilot/db/migrations/`（`env.py` 仅保留在线迁移路径并补全类型注解、读 `DATAPILOT_DATABASE_URL`，`versions/` 不放 `__init__.py`，首个迁移手写 `op.create_table`）；验证对本地 PG 执行 `uv run alembic upgrade head` 与 `downgrade base` 均成功，且 `uv run mypy` 与 `uv run ruff check .` 通过
- [x] 3.3 新增 `deploy/docker-compose.yml`（`pgvector/pgvector:pg17`、`trust`、仅绑 `127.0.0.1:5432`）；验证 `docker compose -f deploy/docker-compose.yml up -d` 后 `pg_isready -U postgres` 返回成功

## 4. 异步存储层

- [x] 4.1 新增 `tests/conftest.py` PG fixture（D8）：Windows 下配置 `SelectorEventLoop` 兼容 `psycopg3` 异步驱动；读 `DATAPILOT_TEST_DATABASE_URL`（本地可直接复用开发库），未设置时本地跳过、`GITHUB_ACTIONS=true` 时失败；会话级 `alembic upgrade head`，用例级 `TRUNCATE`；验证无库时本地运行显示 skipped
- [x] 4.2 实现 `src/datapilot/semantic/store.py` 编辑区操作：按身份证 upsert（仅新增设启用、更新保留原状态、允许跨资产乱序写入；`join` 的 `table_ref` 留空，左右表对称存于 `content`）、读取、按类型 + 模块/表筛选列出（默认不含停用；`join` 按表筛选匹配 `content->>'left_table_ref'` 或 `content->>'right_table_ref'`，按模块筛选精确匹配专属边不含全局边）、停用与显式恢复启用（不存在抛 `NotFoundError`，同状态重复操作幂等），均记录操作人与时间；补充 `tests/unit/test_semantic_store.py` 对应用例（修改中文名仍是同一条、同表不同关联列为两条边、复合列反序仍更新同一条、`join` 行 `table_ref=None` 且按左表和右表筛选均命中、按模块查关联边不含全局边、停用后默认列表不可见、停用/启用不存在抛错与同状态幂等、编辑已停用资产不自动恢复、显式启用恢复、跨资产乱序保存）并在本地 PG 下通过
- [x] 4.3 实现发布与回滚（D6）：发布在 PG `REPEATABLE READ` 单事务内打包、写快照、切指针，捕获底层 `UniqueViolation` 或 `SerializationFailure` 抛 `PublishError`；回滚校验版本存在（不存在抛 `NotFoundError`）后切指针；`get_active_release` 与 `get_release(domain_code, version)` 统一返回 `ReleaseSnapshot | None`（不存在返回 `None`），发布历史按版本倒序（含是否生效、不含正文）；补充用例覆盖首次发布 v1、编辑不影响生效包、再次发布 v2 且 `get_release(v1)` 与发布时一致、发布失败不留快照、使用确定性同步点验证并发发布只成功一个、回滚到 v2、回滚到不存在版本抛 `NotFoundError`、发布人记录，并在本地 PG 下通过

## 5. CI 接入

- [x] 5.1 修改 `.github/workflows/ci.yml` 的 `quality` 任务：增加 `services.postgres`（`pgvector/pgvector:pg17`、`POSTGRES_HOST_AUTH_METHOD=trust`、`pg_isready -U postgres` 健康检查）并在测试步骤注入 `DATAPILOT_TEST_DATABASE_URL`；验证 actionlint 通过且推送后 CI 中存储测试显示为 passed 而非 skipped
- [x] 5.2 运行 `uv run python scripts/verify.py` 全绿；因触及 `risk:red`，按 AGENTS.md 拉起独立子 Agent 仅审发布/回滚的业务语义与事务边界，处理其结论

## Workflow follow-up

- 人工审核通过后执行 `/opsx-archive` 归档本 change，并确认 `openspec/specs/semantic-asset-store/spec.md` 已生成。
