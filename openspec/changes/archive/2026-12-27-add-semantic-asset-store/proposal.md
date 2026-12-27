# Proposal

## Why

语义层总体设计（[10 号文档](../../../docs/10-semantic-layer-design-draft-and-qa.md)）已定稿，但 `src/datapilot/semantic/` 与 `db/` 仍是空包。后续的元数据探查、检索、护栏与治理后台全部依赖"语义资产怎么存、怎么发布、线上读哪一版"，必须先把这块地基落下。按第三轮审查结论，第一阶段拆小：本 change 只做资产模型、PG 存储与发布快照，便于人工逐行审查。

## What Changes

- 新增 8 种语义资产的 Pydantic v2 契约模型（报表模块、数据表/逻辑视图、表字段、编码翻译与俗称、表间关联、指标与计算路径、业务规则与黑话、认证黄金 SQL 案例），各自带"唯一身份证"规则；事件日历按 Q23 决定 Phase 1 不建。
- 新增 PostgreSQL 17 存储：1 张通用编辑表（资产类型 + 唯一身份证 + JSONB 内容 + 启用/停用状态）、1 张只读发布快照表、1 张生效指针表；用 Alembic 管理迁移。
- 新增编辑区操作：按唯一身份证新增或更新（更新不改变已有启用/停用状态）、读取、按模块/表筛选列出、停用与显式恢复启用。
- 新增模块发布与回滚：把一个模块编辑区的当前内容原样打包成不可变快照 `vN` 并在同一事务内切换生效指针；回滚即把指针切回任一历史版本；可读取当前生效包、按版本号读取指定历史快照与发布历史。
- CI 测试阶段新增一个临时 PostgreSQL 服务容器，存储层测试连真 PG；本地未配置测试库时这类测试自动跳过。
- 新增本地开发用 `deploy/docker-compose.yml`（仅 PG）。

**不在本 change 内**（留给后续 change）：发布前 4 项静态体检、影响面查询、YAML 导入导出、向量与 `content_hash`、元数据同步与水位线探测、REST 接口与前端界面。

## Capabilities

### New Capabilities
- `semantic-asset-store`: 8 种语义资产的契约校验与唯一身份证、编辑区增改查、停用与显式恢复启用、模块级不可变发布快照、生效指针切换与回滚、生效包、指定历史快照与发布历史读取。

### Modified Capabilities
- `ci-quality-pipeline`: 离线测试门禁增加临时 PostgreSQL 服务容器，CI 中存储层测试必须实际执行而不得被跳过。

## Impact

- **代码**：新增 `src/datapilot/semantic/`（资产模型、打包与存储逻辑）、`src/datapilot/db/`（SQLAlchemy Core 表定义与 Alembic 迁移）、根目录 `alembic.ini`、对应单元测试。
- **依赖**：新增运行时依赖 `pydantic>=2.11`、`sqlalchemy[asyncio]`、`psycopg[binary,pool]`、`alembic` 与 Windows 条件依赖 `tzdata`（`sys_platform == 'win32'`）；开发依赖 `pytest-asyncio`。
- **CI / 部署**：`.github/workflows/ci.yml` 的 `quality` 任务增加 PG 服务容器与测试库环境变量；新增 `deploy/docker-compose.yml`。
- **无对外接口变化**：本期没有 REST 接口与界面，验收以自动化测试为准。
