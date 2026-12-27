# Proposal

## Why

语义层存储底座（`semantic-asset-store`）已落地 8 种资产契约、PostgreSQL 17 编辑区与不可变快照发布/回滚，但目前仍缺少三个日常可用前必须补齐的环节：发布时没有静态"安检"（公式语法错误、引用缺失、别名撞车、敏感列误用都会直接发上线）；修改或停用旧表/指标前无法查清连锁影响；批量灌入和备份 `tianji_bi` 真实配置缺少 YAML 入口。本 change 补齐 [10 号文档](../../../docs/10-semantic-layer-design-draft-and-qa.md) §7.2 中 Spec 1 的剩余治理能力（不含向量索引），让"录入 → 体检 → 查影响 → 发布"形成闭环。

## What Changes

- **发布前 4 项静态体检（红黄分档）**：检查引用完整性（含严格列引用）、名称与同义词撞车、基于 `sqlglot` 的 SQL 语法与只读安全白名单、权限隐私红线与单位/分区规范提醒；**BREAKING**：`publish()` 自动执行静态体检，存在任一红牌（Error）时拒绝发布并列出全部问题，仅存在黄牌（Warning）时正常放行。
- **只读影响面分析**：支持查询修改或停用某张数据表、某个表字段或某个指标时波及的下游资产（包含复合指标递归依赖与黄金案例 SQL 表引用）；保持纯只读，不硬拦 `disable_asset()`，发布时由静态体检兜底防断链。
- **YAML 增量导入导出**：采用 8 类可选分段统一结构，支持单文件与目录双输入、按模块稳定排序导出为单个 YAML；仅按唯一身份证增量增改（绝不隐式停用文件外旧资产）；每条支持可选 `status` 显式启停（缺省不复活旧停用项并在预览中显式提醒）；提供 Dry-run 差异预览与单事务原子提交，提前拦截批内重复身份证。
- **极薄本地 CLI**：仅用标准库 `argparse` 提供 `uv run python -m datapilot.semantic ...` 入口，覆盖 `import [--dry-run]`、`export`、`lint`、`impact`、`publish`、`rollback`，无需等待 Web 后台即可用真实配置跑通流程。
- **零数据库迁移**：复用现有 3 张语义层表（`semantic_assets`、`semantic_domain_releases`、`semantic_active_releases`）。

**不在本 change 内**（留给后续 change）：`content_hash` 与 `halfvec` 向量刷新（归 Spec 3 混合检索）、数仓连接/元数据同步/水位线与发布冒烟预览（Spec 2）、REST API 与 Web 治理后台界面（Spec 5）。

## Capabilities

### New Capabilities
- `semantic-governance-tools`: 发布前 4 项静态体检（红黄分档）、表/字段/指标只读影响面分析、8 分段 YAML 增量导入导出（含 Dry-run 差异预览与原子提交）及极薄本地 CLI。

### Modified Capabilities
- `semantic-asset-store`: 发布流程（`Whole-module immutable publish` 与 `Publish failure leaves no partial state`）接入 4 项静态体检，存在红牌问题时拒绝发布且不留快照与指针变化；仅存在黄牌提醒时允许发布。

## Impact

- **代码**：`src/datapilot/semantic/` 新增 `linter.py`、`impact.py`、`yaml_io.py`、`cli.py`、`__main__.py`，更新 `errors.py`（新增 `YamlImportError`）与 `store.py`（接入体检、影响面、YAML 读写）；`tests/unit/` 新增 `test_semantic_linter.py`、`test_semantic_impact.py`、`test_semantic_yaml.py`、`test_semantic_cli.py`，并更新 `test_semantic_store.py` 现有种子数据补齐被严格引用校验要求的关键列（`stat_date`、`asset_type`、`project_id`、`id`）及新增回归用例。
- **依赖**：`pyproject.toml`（触发 `risk:red`）与 `uv.lock` 新增运行时依赖 `sqlglot`（优先评估 `sqlglot[c]`，若 Windows Python 3.12 无预编译 wheel 则回退纯 Python `sqlglot`）与 `pyyaml`，开发依赖新增 `types-PyYAML` 供 `mypy` 检查。
- **数据库 / 对外接口**：无表结构迁移；无 REST API 变化，验收以自动化测试和本地 CLI 实操为准。
