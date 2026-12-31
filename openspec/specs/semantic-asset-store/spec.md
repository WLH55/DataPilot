# semantic-asset-store Specification

## Purpose

Stores DataPilot semantic-layer assets in PostgreSQL with per-type contract validation and stable identities, and publishes each report module as an immutable versioned snapshot behind a switchable active pointer.

## Requirements

### Requirement: Asset contract validation
系统 SHALL 支持 8 种语义资产类型：报表模块、数据表/逻辑视图、表字段、编码翻译与俗称、表间关联、指标与计算路径、业务规则与黑话、认证黄金 SQL 案例。保存时 MUST 按该类型契约校验内容，缺少必填项、必填文本为空白、`table_ref` 格式非法（须为 `{datasource}:{table_fqn}` 且不含 `|` 与空白）、时区非合法 IANA 时区、`domain.table_refs` 含重复项、`join.cardinality` 不在 4 态枚举（`one_to_one` / `many_to_one` / `one_to_many` / `many_to_many`）内、复合指标 `depends_on_tables` 与 `depends_on_metrics` 同时为空、取值越界或包含未定义字段时 MUST 拒绝保存并指出具体字段，编辑区不得留下任何改动。

#### Scenario: 合法资产保存成功
- **WHEN** 提交一个字段齐全且取值合法的表字段资产
- **THEN** 保存成功，再次读取得到与提交一致的内容

#### Scenario: 未定义字段被拒绝
- **WHEN** 提交的指标资产里带有契约中不存在的字段
- **THEN** 保存被拒绝，错误信息指出该字段名，编辑区无任何变化

#### Scenario: 单表指标缺少计算路径被拒绝
- **WHEN** 提交一个单表指标但计算路径列表为空
- **THEN** 保存被拒绝，错误信息指出计算路径至少需要 1 条

#### Scenario: 非法 table_ref 或无效时区被拒绝
- **WHEN** 提交的数据表使用不含 `:` 的 `table_ref` 或非法的 IANA 时区名（如 `UTC+8`）
- **THEN** 保存被拒绝并指出具体字段，编辑区无任何变化

#### Scenario: 复合指标无任何依赖被拒绝
- **WHEN** 提交的复合指标同时将 `depends_on_tables` 与 `depends_on_metrics` 设为空
- **THEN** 保存被拒绝并提示至少需要声明一个依赖表或子指标

### Requirement: Stable asset identity
每种资产 MUST 由其"唯一身份证"确定是不是同一条记录：报表模块按模块代号；数据表按数据源 + 物理表名；表字段按所属表 + 字段名；编码翻译按所属表 + 字段名 + 原始值；表间关联按适用作用域 + 左表及关联列 + 右表及关联列（复合关联列在计算身份证时按列对排序归一化，不受输入顺序影响）；指标、规则、黄金案例按所属模块 + 代号。保存已存在身份证的资产 SHALL 更新原记录而非新增。

#### Scenario: 修改中文名仍更新同一条
- **WHEN** 已存在代号为 `ad_spend` 的指标，再次保存同模块同代号、但中文名从"花费"改为"广告消耗"的指标
- **THEN** 该模块下仍只有 1 条 `ad_spend` 指标，中文名为"广告消耗"

#### Scenario: 同一对表的不同关联列视为不同关联边
- **WHEN** 同一对表分别保存"按创建日关联"和"按结算日关联"两条关联边，关联列不同
- **THEN** 编辑区存在 2 条独立的关联边

#### Scenario: 复合关联列顺序不同仍视为同一条关联边
- **WHEN** 同一对表先后保存关联列对 `[{a, x}, {b, y}]` 和 `[{b, y}, {a, x}]` 的关联边（作用域相同）
- **THEN** 编辑区仍只有 1 条关联边，后一次保存更新原记录

### Requirement: Edit area isolation from live reads
编辑区的新增、更新和停用 MUST NOT 改变任何模块当前生效的发布包内容，直到该模块再次发布。

#### Scenario: 发布后编辑不影响线上
- **WHEN** 模块已发布 `v1`，随后在编辑区修改其中一个指标的计算公式
- **THEN** 读取该模块生效包仍得到 `v1` 中的旧公式

### Requirement: Asset disabling
系统 SHALL 支持停用与显式恢复启用资产。停用的资产默认不出现在列表结果中（可显式要求包含），且 MUST NOT 进入之后的发布包；更新已停用资产的内容 MUST 保留其 `disabled` 状态而不自动恢复启用；停用或恢复启用不存在的资产身份证 MUST 失败并报未找到错误，重复设置同一状态 SHALL 幂等成功。

#### Scenario: 停用资产不进下次发布
- **WHEN** 停用模块中的一条业务规则后发布该模块
- **THEN** 新发布包中不包含该规则

#### Scenario: 停用不存在的资产失败
- **WHEN** 对编辑区中不存在的资产身份证执行停用
- **THEN** 操作失败并报未找到错误

#### Scenario: 修改已停用资产不自动恢复启用
- **WHEN** 对已停用的资产再次保存同一身份证的更新内容
- **THEN** 内容与操作人被更新，但资产仍保持停用状态且不出现在默认列表中

#### Scenario: 显式恢复启用资产
- **WHEN** 对已停用的资产执行显式恢复启用
- **THEN** 该资产恢复为启用状态并出现在默认列表中

### Requirement: Scoped asset listing
系统 SHALL 支持按资产类型列出资产，并可按所属模块或所属表筛选。按所属表筛选表间关联时 MUST 同时匹配左表与右表；按所属模块筛选表间关联时 SHALL 仅返回作用域精确为该模块的关联边（不含全局边）。

#### Scenario: 按表列出字段
- **WHEN** 按某张数据表筛选列出表字段
- **THEN** 只返回该表下启用的字段

#### Scenario: 按表列出关联边同时命中左表与右表
- **WHEN** 存在一条 `事实表 -> projects` 的关联边，按 `projects` 筛选列出表间关联
- **THEN** 返回包含该条关联边的结果

### Requirement: Whole-module immutable publish
发布一个模块时，系统 SHALL 在同一 `REPEATABLE READ` 事务内先对该模块编辑区当前全部启用内容执行 4 项静态体检（引用完整性、名称/同义词撞车、SQL 语法安全白名单、权限与单位声明完整性）。仅当不存在红牌（`error`）级问题时，系统 SHALL 把该模块编辑区当前全部启用内容原样打包为一个不可变快照，版本号在该模块内从 1 起递增，并在同一事务内把该模块的生效指针指向新快照。仅存在黄牌（`warning`）级提醒时允许正常发布。发布包 MUST 包含：模块本身；模块绑定的数据表；这些表的字段与编码翻译；两端都在绑定表内、且作用域为全局或本模块的关联边；本模块的指标、规则与黄金案例。已写入的快照 MUST NOT 被修改。

#### Scenario: 首次发布生成 v1 并生效
- **WHEN** 对从未发布过且静态体检无红牌的模块执行发布
- **THEN** 生成版本 1 的快照，该模块生效包即为此快照

#### Scenario: 其他模块的资产不进入发布包
- **WHEN** 模块 A 绑定表 T1，模块 B 绑定表 T2，且存在一条连接 T1 与 T2 的全局关联边，发布模块 A
- **THEN** 发布包包含 T1 及其字段，不包含 T2、T2 的字段、模块 B 的指标以及该跨模块关联边

#### Scenario: 再次发布版本递增且旧快照不变
- **WHEN** 模块已有 `v1`，修改编辑区且仍通过静态体检后再次发布
- **THEN** 生成 `v2` 并生效，读取 `v1` 快照内容与其发布时完全一致

#### Scenario: 仅存在黄牌提醒仍可发布
- **WHEN** 模块存在未填 `unit` 的指标或未填 `partition_column` 的业务表等黄牌提醒，但无任何红牌问题
- **THEN** 发布成功生成新快照并切换生效指针

### Requirement: Publish failure leaves no partial state
当模块不存在或已停用、模块绑定的任一数据表不存在或已停用、或发布前静态体检存在任一红牌（`error`）问题时，发布 MUST 失败并抛出 `PublishError` 列出全部问题项；失败时 MUST NOT 产生新快照，生效指针保持不变。

#### Scenario: 绑定表缺失导致发布失败
- **WHEN** 模块绑定了一张编辑区中不存在的表并执行发布
- **THEN** 发布失败并指出缺失的表，快照数量与生效版本均不变

#### Scenario: 静态体检存在红牌导致发布失败
- **WHEN** 模块存在引用列未登记、同义词撞车、非法 SQL 或隐私列违规等任一红牌问题并执行发布
- **THEN** 发布失败并抛出 `PublishError`（携带全部红牌问题清单），快照数量与生效版本均不变

### Requirement: Concurrent publish safety
同一模块被同时发布时，系统 MUST 保证不会产生重复版本号；冲突的那次发布 SHALL 失败并提示重试，且不留下部分写入。

#### Scenario: 两人同时发布同一模块
- **WHEN** 两个发布请求针对同一模块并发执行
- **THEN** 最多一个成功生成新版本，另一个返回冲突错误，版本号不重复

### Requirement: Rollback by pointer switch
系统 SHALL 支持把模块生效指针切换到该模块任一已存在的历史版本，切换不修改任何快照内容。指定版本不存在时 MUST 失败且指针不变。

#### Scenario: 回滚到上一版
- **WHEN** 模块当前生效 `v3`，执行回滚到 `v2`
- **THEN** 读取该模块生效包得到 `v2` 的内容，`v3` 快照仍然保留

#### Scenario: 回滚到不存在的版本
- **WHEN** 对只有 `v1`、`v2` 的模块执行回滚到 `v5`
- **THEN** 回滚失败并提示版本不存在，生效版本不变

### Requirement: Active package and release history reads
系统 SHALL 支持读取模块当前生效的发布快照与按版本号读取指定历史快照，两者均返回包含快照 ID（`release_id`）、模块代号、版本号、发布人、发布时间与发布包正文的统一快照对象（不存在或从未发布时返回空）；读取历史快照时 SHALL 忽略未知旧字段以兼容后续字段演进。系统同时 SHALL 支持按版本倒序列出发布历史；历史列表 MUST 包含版本号、发布人、发布时间与是否为当前生效版本，且不返回发布包正文。

#### Scenario: 读取发布历史
- **WHEN** 模块发布过 `v1`、`v2` 后回滚到 `v1`
- **THEN** 历史列表依次为 `v2`、`v1`，其中 `v1` 标记为当前生效

#### Scenario: 按版本号读取指定历史快照
- **WHEN** 模块已发布 `v1` 和 `v2`，按 `(domain_code, version=1)` 读取快照
- **THEN** 返回 `v1` 的元信息与发布时一致的发布包正文，不受后续编辑或 `v2` 发布影响

### Requirement: Actor attribution
资产的每次保存、停用与恢复启用 MUST 记录操作人与时间；每个快照 MUST 记录发布人与发布时间；生效指针的每次切换 MUST 记录操作人与时间。

#### Scenario: 发布记录发布人
- **WHEN** 用户 `alice` 发布某模块
- **THEN** 该模块发布历史中最新版本的发布人为 `alice`

### Requirement: Physical SQL data_type propagation into ColumnAsset and ReleasePackage
`ColumnAsset` SHALL 新增向后兼容的可选字段 `data_type: str | None = None` 用于记录底层数仓物理 SQL 类型。数仓同步生成新列草稿时 MUST 自动填充 `data_type`；`SemanticAssetStore.publish()` 在 `REPEATABLE READ` 事务内打包 `ReleasePackage` 时，MUST 读取绑定表对应的 `warehouse_table_states.columns_snapshot` 并为缺失 `data_type` 的列补齐物理 SQL 类型，使发布快照与下游 `GuardrailContext` 在 0 行查询时也能获得确定性物理列类型。

#### Scenario: Warehouse sync populates ColumnAsset.data_type for discovered columns
- **WHEN** 对包含 `stat_date DATE`、`project_id BIGINT`、`cost_micros BIGINT` 的数仓表执行表列同步
- **THEN** 生成的 `ColumnAsset` 草稿自动携带对应的 `data_type`（如 `"DATE"`、`"BIGINT"`）

#### Scenario: Publish enriches ReleasePackage from warehouse_table_states without breaking legacy columns
- **WHEN** 某模块内已有旧列未手动填 `data_type`，但 `warehouse_table_states.columns_snapshot` 已记录其物理类型，管理员执行 `publish()`
- **THEN** 生成的不可变 `ReleasePackage` 快照中该列自动带上物理 `data_type`；读取历史无 `data_type` 的旧发布快照时仍正常反序列化为 `None`
