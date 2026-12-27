# Design

## Context

- 动机见 proposal.md；行为契约见 `specs/semantic-asset-store/spec.md` 与 `specs/ci-quality-pipeline/spec.md`。
- 现状：`src/datapilot/` 各子包只有空 `__init__.py`，`pyproject.toml` 无运行时依赖，`deploy/` 为空。
- 已定约束：PG 17 单库 + SQLAlchemy 2.0 Core（禁 ORM、禁 `asyncpg`）+ `psycopg3` + Alembic（08 号文档）；FastAPI / LangGraph 全异步，故存储层采用异步访问；`db/`、`pyproject.toml`、`.github/workflows/` 属 `risk:red` 路径。
- grill-me 已定：拆小范围（本 change 不含体检 / 影响面 / YAML / 向量）；编辑区用 1 张通用 JSONB 表；CI 用临时 PG 服务容器跑存储测试；8 种资产字段按 10 号文档 2.1 起草，在本文件一次审定。

## Goals / Non-Goals

**Goals:**
- 8 种资产契约一次审定，字段放 JSONB，后续增减字段无需改表迁移。
- 发布打包逻辑写成纯函数，可离线单测；存储层只负责读写与事务。

**Non-Goals:**
- 机器生成字段（字段物理类型、表结构指纹、数据水位线、关联边实测结果）——由元数据探查 change 补进 JSONB 契约。
- 内存缓存生效包、按 `content_hash` 刷向量——由检索 change 实现。
- 权限鉴权：本期 `actor` 由调用方传入字符串，不校验身份。
- 分页：列表接口暂不分页，分页随治理后台 REST 接口一起做。

## Decisions

### D1 代码落位

| 位置 | 内容 |
|---|---|
| `src/datapilot/semantic/assets.py` | 8 种资产 Pydantic 模型、`AssetType` 枚举、各类型"唯一身份证"计算 |
| `src/datapilot/semantic/release.py` | 纯函数：输入模块 + 候选资产，输出发布包（含绑定表缺失检查） |
| `src/datapilot/core/errors.py` | 全局通用基础异常（`DataPilotError`、`NotFoundError`） |
| `src/datapilot/semantic/errors.py` | 语义层专属异常（`PublishError`，继承 `DataPilotError`） |
| `src/datapilot/semantic/store.py` | 异步存储：编辑区增改查/停用/显式恢复启用、发布、回滚、读生效包/指定历史快照与发布历史；统一快照对象 `ReleaseSnapshot` |
| `src/datapilot/db/tables.py` | SQLAlchemy Core `MetaData` 与 3 张表定义（单一事实源） |
| `src/datapilot/db/migrations/` + 根目录 `alembic.ini` | Alembic 环境与首个迁移 |

`core/` 仅放跨模块通用的基类异常（`DataPilotError` / `NotFoundError`），不塞入语义层专属业务异常。

### D2 三张表

**`semantic_assets`（编辑区，每条资产 1 行）**

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | bigint identity PK | |
| `asset_type` | text | 8 种之一 |
| `asset_key` | text | 唯一身份证拼成的规范字符串 |
| `domain_code` | text NULL | 模块级资产（模块、指标、规则、黄金案例、模块作用域关联边）的所属模块 |
| `table_ref` | text NULL | 表级资产（数据表、字段、编码翻译）的所属表；关联边留空（左右表对称存于 `content`） |
| `content` | jsonb | 经 Pydantic 校验后的完整内容 |
| `status` | text | `active` / `disabled` |
| `updated_by` / `updated_at` | text / timestamptz | |

约束与索引：`UNIQUE (asset_type, asset_key)`；索引 `(asset_type, domain_code)`、`(asset_type, table_ref)`；为 `join` 建两条局部表达式索引 `((content->>'left_table_ref')) WHERE asset_type = 'join'` 与 `((content->>'right_table_ref')) WHERE asset_type = 'join'`（不加冗余列且保持 `table_ref` 语义纯粹，按表筛选与打包时左右表对称走索引）。
`domain_code` / `table_ref` 冗余出来是为了让打包和列表只按索引读一个模块或一张表的数据——3,000 张表时全库字段可能有十万行，不能整表读进内存。

编辑区读写与列表语义约定：
- 按 `domain_code` 列出 `join` 时仅精确匹配 `domain_code`（不含全局边 `scope=None`），避免和打包范围混淆。
- 编辑区保存允许跨资产乱序写入（不校验引用的表或指标是否已存在或启用），引用完整性由发布打包及后续体检把关。
- `upsert_asset()` 仅在首次插入时设 `status='active'`，更新已有记录时保留原 `status`，避免改备注误复活已停用资产。
- `disable_asset()` / `enable_asset()` 显式切换状态，对不存在的 `(asset_type, asset_key)` 抛 `NotFoundError`，对目标状态已一致的资产幂等成功。

**`semantic_domain_releases`（只读快照，每次发布 1 行）**：`id` bigint identity PK、`domain_code`、`version` int、`package` jsonb、`published_by`、`published_at`；`UNIQUE (domain_code, version)`。代码只 INSERT 不 UPDATE。

**`semantic_active_releases`（生效指针，每模块 1 行）**：`domain_code` PK、`release_id` FK → `semantic_domain_releases.id`、`updated_by`、`updated_at`。

- 为什么指针单独一张表而不是快照表上加 `is_active`：切换只改 1 行，语义直观；快照表因此保持"只插入"。
- 编辑区用通用表而非 8 张专表：见 grill-me 结论；代价是数据库层不约束字段，由 Pydantic 在写入边界兜住。

### D3 唯一身份证与 `table_ref`

- `table_ref = "{datasource}:{table_fqn}"`，如 `doris_main:tianji_bi.ads_google_ads_realtime_daily`。字段、编码翻译、关联边、指标计算路径都用 `table_ref` 指向表。
- `asset_key` 规则（`|` 分隔）：

| 类型 | `asset_key` |
|---|---|
| domain | `{code}` |
| table | `{table_ref}` |
| column | `{table_ref}\|{column_name}` |
| value_anchor | `{table_ref}\|{column_name}\|{raw_value}` |
| join | `{scope 或 *}\|{left_table_ref}({左列逗号连接})\|{right_table_ref}({右列逗号连接})`（计算身份证时复合列按 `(left_column, right_column)` 字典序排序归一化，保留 `content.on` 原输入顺序） |
| metric / rule / verified_query | `{domain_code}\|{code}` |

- 代号（`code`）格式统一 `^[a-z][a-z0-9_]{0,63}$`。10 号文档"界面新建时系统自动生成代号"属于治理后台 change，本期代号由调用方提供。
- 标识符与必填文本校验：
  - `table_ref` 必须为 `{datasource}:{table_fqn}`（恰好 1 个 `:`，冒号两侧非空，且不含 `|` 与空白字符）。
  - `datasource`、`table_fqn`、`column_name` 必须非空，且不含 `|` 与空白字符。
  - 所有必填文本（`name`、`question`、`sql`、`expression`、`algorithm`、`reference_sql`，以及非空的 `view_sql`、`rule.description`）先 `strip` 且不能为空串；`value_anchor.raw_value` 必须非空（允许内部空格，如 `"United States"`）。
  - `domain.table_refs` 禁止重复项。

### D4 8 种资产字段清单（待用户逐项审阅）

公共约定：写严读宽——构造/保存入口使用 `extra="forbid"` 严防拼错或塞入未定义字段；从库读取不可变历史快照时忽略未知旧字段（`pydantic>=2.11` 的 `model_validate(..., extra="ignore")`），后续新增字段一律带默认值、破坏性改动升 `format_version`。`synonyms` 默认空列表；SQL 片段字段本期只存不校验（语法白名单属发布前体检 change）。

**① 报表模块 `domain`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `code` | str | `realtime` |
| `name` | str | 实时看板 |
| `description` | str = "" | |
| `synonyms` | list[str] | 实时、看板 |
| `table_refs` | list[str] | 模块绑定的表（模块-表多对多绑定就存在这里） |

**② 数据表 / 逻辑视图 `table`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `datasource` | str | `doris_main` |
| `table_fqn` | str | `tianji_bi.ads_google_ads_realtime_daily`；逻辑视图填逻辑名 |
| `name` | str | 实时投放日表 |
| `description` | str = "" | |
| `synonyms` | list[str] | 表的中文别名/俗称（默认空列表） |
| `category` | `business` / `dictionary` | 业务数据表 / 字典与配置表 |
| `grain` | str \| None | 大白话粒度，如"每个广告组每天一行" |
| `view_sql` | str \| None | 有值即逻辑视图（如冷热表 `UNION ALL`）；传入时不得为空白 |
| `default_filter` | str \| None | `is_deleted = 0` |
| `partition_column` | str \| None | `stat_date` |
| `timezone` | str = `"UTC"` | IANA 时区名，经标准库 `zoneinfo.ZoneInfo` 强校验（Windows 依赖条件包 `tzdata`） |
| `lookback_days` | int ≥ 0 = 0 | 回溯稳定天数 |
| `week_start` | int 1–7 = 1 | 周起始日，1 = 周一 |

**③ 表字段 `column`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `table_ref` | str | |
| `column_name` | str | `cost_micros` |
| `name` | str | 花费（微美元） |
| `description` | str = "" | |
| `synonyms` | list[str] | 消耗 |
| `conversion_hint` | str \| None | `cost_micros / 1000000.0` |
| `additivity` | `additive` / `semi_additive` / `non_additive` / None | 仅度量列填写 |
| `unit` | str \| None | `USD` / `%` / `ratio_0_1` |
| `privacy` | `normal` / `masked` / `pii` / `confidential` = `normal` | 正常 / 脱敏 / PII 禁入模型 / 机密封锁 |
| `rls_dimension` | str \| None | 行权限维度名，如 `country`（员工可见范围由 RBAC 配置） |

**④ 编码翻译与俗称 `value_anchor`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `table_ref` / `column_name` | str | `asset_type` |
| `raw_value` | str | `2` |
| `label` | str | 视频 |
| `synonyms` | list[str] | 短视频 |

**⑤ 表间关联 `join`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `scope` | str \| None | 模块代号；None = 全局可用 |
| `left_table_ref` / `right_table_ref` | str | 有向边 |
| `on` | list[{`left_column`, `right_column`}]，≥ 1 | 支持复合多列 |
| `extra_condition` | str \| None | 区间条件，如生效日期 `BETWEEN` |
| `cardinality` | `one_to_one` / `many_to_one` / `one_to_many` / `many_to_many` | `one_to_one` / `many_to_one` 安全直连；`one_to_many` / `many_to_many` 禁止直连，须先预聚合 |
| `note` | str = "" | 中文业务备注，如"按结算日关联" |

跨库（Doris + MySQL）不设字段，由两端 `datasource` 不同推出。

**⑥ 指标与计算路径 `metric`**（按 `kind` 区分两种）

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `domain_code` / `code` | str | `realtime` / `ad_spend` |
| `name` | str | 广告消耗 |
| `description` | str = "" | |
| `synonyms` | list[str] | 花费、烧了多少钱 |
| `unit` | str \| None | `USD` |
| `additivity` | 三态 | |
| `kind` = `single` | — | 单表指标 |
| `routes` | list[Route]，≥ 1 | 严格多选一，AI 按说明自选 |
| `kind` = `composite` | — | 跨 N 表复合指标 |
| `depends_on_tables` | list[str] | table_ref 清单（与 `depends_on_metrics` 至少填其一） |
| `depends_on_metrics` | list[str] | 子指标代号（与 `depends_on_tables` 至少填其一） |
| `algorithm` | str | 算法大白话说明 |
| `reference_sql` | str | 认证参考 SQL / CTE |

Route：`table_ref`、`expression`（如 `SUM(cost_micros) / 1000000.0`）、`filter: str | None`、`dimensions: list[str] = []`（支持的维度列）、`note: str = ""`（快慢说明，如"日汇总表，快，无小时"）。

**⑦ 业务规则与黑话 `rule`**

| 字段 | 类型 | 说明 / 例子 |
|---|---|---|
| `domain_code` / `code` | str | `organic` |
| `name` | str | 自然量 |
| `synonyms` | list[str] | 用户提到即触发 |
| `description` | str | 规则正文 / 排坑提醒 |
| `sql_condition` | str \| None | `campaign_id = 0 AND ad_group_id = 0` |
| `bound_table_refs` | list[str] | 查到这些表时强制带出 |
| `bound_metric_codes` | list[str] | 查到这些指标时强制带出 |

**⑧ 认证黄金 SQL 案例 `verified_query`**

| 字段 | 类型 | 说明 |
|---|---|---|
| `domain_code` / `code` | str | |
| `question` | str | 标准问法 |
| `sql` | str | 认证 SQL |
| `note` | str = "" | |

### D5 发布包结构与打包规则

```json
{
  "format_version": 1,
  "domain": {...},
  "tables": [...], "columns": [...], "value_anchors": [...], "joins": [...],
  "metrics": [...], "rules": [...], "verified_queries": [...]
}
```

- 每项为对应资产的 `content`；各列表按 `asset_key` 排序，同一份编辑区内容打出的包字节级一致，便于对比两个版本。
- 读取范围：模块行 → `table_refs` 对应的表 → 这些表的字段/编码翻译 → `left_table_ref` 与 `right_table_ref` 均在绑定表内且作用域为全局或本模块的关联边（走局部表达式索引） → 本模块的指标/规则/黄金案例；全部只取 `active`。
- 只校验"打包本身离不开"的引用：模块存在且启用、绑定表全部存在且启用。指标路径引用的表是否在模块内、规则绑定的指标是否存在等，留给发布前体检 change。
- 快照读取统一返回 `ReleaseSnapshot | None`（含 `release_id`、`domain_code`、`version`、`published_by`、`published_at`、`package`）：`get_active_release(domain_code)` 读当前生效快照，`get_release(domain_code, version)` 按版本号读指定历史快照（用于版本验证与历史溯源）；不存在时返回 `None`。

### D6 事务与并发

- 发布：在 PG `REPEATABLE READ` 隔离级别单事务内 `SELECT max(version)` → 打包 → INSERT 快照 → UPSERT 指针，确保打包读取到编辑区的瞬时一致状态（杜绝发布中途编辑提交导致"半新半旧"的撕裂快照）。捕获底层 `UniqueViolation` 或 `SerializationFailure`（`40001`）后抛 `PublishError("并发发布冲突，请重试")`，事务整体回滚；其他数据库异常不吞并原样抛出。
- 回滚：单事务内校验 `(domain_code, version)` 存在（不存在则抛 `NotFoundError`）→ UPDATE 指针。
- 不用 `SERIALIZABLE` 或显式行锁：`REPEATABLE READ` 配合 `UNIQUE (domain_code, version)` 足以同时防快照撕裂与并发撞号，且更简单。

### D7 异步访问与迁移

- 应用：`create_async_engine("postgresql+psycopg://...")`（依赖 `sqlalchemy[asyncio]` 补齐异步必需的 `greenlet`）；`store.py` 接收 `AsyncEngine`，用 SQLAlchemy Core 表达式，JSONB 用 `sqlalchemy.dialects.postgresql.JSONB`。
- Alembic：同一 URL 走同步 psycopg 驱动执行迁移；URL 从环境变量 `DATAPILOT_DATABASE_URL` 读取。迁移手写 `op.create_table`，不调用 `metadata.create_all`；`src/datapilot/db/migrations/env.py` 仅保留在线迁移路径并补全类型注解，`versions/` 不放 `__init__.py`，确保通过 `mypy` 与 `ruff`。
- 暂不引入 `pydantic-settings` 配置类：本期只有一个数据库 URL，等 API 层出现再统一。

### D8 测试与 CI

- 离线单测（无需 PG）：资产契约校验与 `asset_key` 计算、打包纯函数（含跨模块排除、缺表报错、排序确定性）。
- 存储测试（需 PG）：`pyproject.toml` 配置 `asyncio_mode = "auto"`；`tests/conftest.py` 在 Windows 下配置 `SelectorEventLoop`（兼容 `psycopg3` 异步驱动）并提供 fixture——读 `DATAPILOT_TEST_DATABASE_URL`；未设置时本地 `pytest.skip`，若 `GITHUB_ACTIONS=true` 则直接失败，防止 CI 静默跳过。会话开始跑一次 `alembic upgrade head`（顺带验证迁移），每个用例前 `TRUNCATE` 3 张表。并发发布单测使用确定性同步点，避免纯靠时序竞态偶发失败。
- CI 用 `GITHUB_ACTIONS` 而不是 `CI` 判断：本地部分工具默认设置 `CI=1`，会误伤本地运行。
- `ci.yml` 的 `quality` 任务增加 `services.postgres`（`pgvector/pgvector:pg17`，`POSTGRES_HOST_AUTH_METHOD=trust`，健康检查 `pg_isready -U postgres`）并注入 `DATAPILOT_TEST_DATABASE_URL`；`trust` 免密码，仓库不出现任何口令。
- `deploy/docker-compose.yml`：同镜像、`trust`、端口只绑 `127.0.0.1:5432`，供本地开发与测试（本地开发库可直接用于跑测试，不做双库隔离）。

## Risks / Trade-offs

- [JSONB 字段数据库层无约束，绕过代码直接写库可能写入脏数据；不可变历史快照未来可能留有旧字段] → 所有写入入口经 Pydantic `extra="forbid"` 严格校验，拦截脏数据与错字段；读取不可变历史快照时忽略未知旧字段（写严读宽），后续新增字段一律带默认值、破坏性改动升 `format_version`。
- [改动体积超 400 行且触及 `risk:red`（`db/`、`pyproject.toml`、`ci.yml`）] → tasks 分两组提交：先交离线可测的资产模型与打包纯函数，再交存储层、迁移与 CI；red 部分按 AGENTS.md 由独立子 Agent 只审业务语义与边界。
- [`pgvector/pgvector:pg17` 镜像未按 digest 固定] → 与现有 Dockerfile 基础镜像策略一致；供应链规范目前只要求 Actions 固定 SHA，如需镜像 digest 固定另起 change。
- [发布包随模块变大（数百张表时可达数 MB JSONB）] → 单行 JSONB 上限 1 GB，远未触顶；生效包内存缓存由检索 change 负责。

## Migration Plan

- 全新表，无存量数据迁移。上线顺序：部署 PG → `alembic upgrade head` → 应用启动。
- 回退：`alembic downgrade base` 删除 3 张表（本期无线上数据，可直接回退）。
