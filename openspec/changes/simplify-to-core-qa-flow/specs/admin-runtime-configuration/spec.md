## ADDED Requirements

### Requirement: 数据源在线管理与适配器热重载
平台管理员 SHALL 能通过 `/api/v1/admin/datasources` 新增、编辑、删除、启停和测试 Doris/MySQL 数据源。密码 MUST 经 `CredentialCipher` 加密后入库，任何响应 MUST NOT 返回明文或密文密码；编辑时未提交密码 MUST 保留原密码。保存成功后 MUST 热重载运行期 `WarehouseAdapter` 集合，无需重启服务。

#### Scenario: 新增数据源后无需重启即可问数
- **WHEN** 管理员新增一个连通性测试通过的 MySQL 数据源并保存
- **THEN** 数据库中只存加密后的密码，接口响应不包含任何密码字段，且下一次问数即可在该数据源上执行查询

#### Scenario: 普通用户无法访问数据源管理
- **WHEN** 非管理员用户调用任一 `/api/v1/admin/datasources` 端点
- **THEN** 接口返回 HTTP 403

### Requirement: 双层模型配置池在线管理与五角色热重载
平台管理员 SHALL 能通过 `/api/v1/admin/models` 维护可复用的加密模型配置池（`llm_model_profiles`），并将池中条目按类型严格绑定到 `default`、`reasoning`、`fast`、`judge`、`embed` 五个角色（严禁将 `chat` 模型绑给 `embed` 或反之），以及执行连通性测试。API Key MUST 加密入库且响应只返回脱敏结果；PostgreSQL 中的配置 MUST 优先于 `.env`。保存后 MUST 热重载 `LlmRouter`；当 Embed 模型发生变化时，响应 MUST 提示需要重建向量索引。

#### Scenario: 保存模型配置后立即生效
- **WHEN** 管理员在模型配置池新增或编辑模型条目并切换默认/分角色绑定后保存
- **THEN** 后续问数请求使用新配置，且接口响应中的 API Key 已脱敏

#### Scenario: 跨类型绑定模型角色被拒绝
- **WHEN** 管理员尝试将 `chat` 类型配置条目绑定到 `embed` 角色
- **THEN** 接口返回校验错误并拒绝保存

### Requirement: 语义资产管理、扫描预览审阅、全类型认证与向量重建
平台管理员 SHALL 能通过 `/api/v1/admin/semantic/*` 完成以下操作：通过只读 `draft-preview` 扫描数据源并展示 `new / drifted / unchanged` 差异后再选择性 `draft-commit` 入库（提交漂移表时联动标记依赖认证指标为 `incompatible` 并返回受影响清单）；对表/列、指标、术语、业务规则、Few-shot、值锚点做增删改、状态切换与全类型一键认证（`draft` / `incompatible` → `certified`）及规则启停；以 `SemanticBundle` 格式导入 YAML/JSON（支持先 `dry_run` 预览再提交）和导出；一键重建 `semantic_embeddings`。导入 MUST 是幂等的。

#### Scenario: YAML 先预览后提交
- **WHEN** 管理员以 `dry_run=true` 上传一个合法的 `SemanticBundle` YAML，确认预览后再以 `dry_run=false` 提交
- **THEN** 预览阶段不写库，只返回将新增或更新的资产数量；提交后资产入库，重复提交同一文件不会产生重复记录

#### Scenario: 非法 YAML 被拒绝
- **WHEN** 上传的 YAML 不符合 `SemanticBundle` 校验规则
- **THEN** 接口返回结构化校验错误，且不写入任何资产

### Requirement: Trace 步骤级耗时审计
平台管理员 SHALL 能通过 `GET /api/v1/admin/audit/traces` 查询每轮问数的总耗时、Token 统计、状态以及由 OTel 导出器写入的 `spans_json` 步骤耗时明细（每步含 `name`、`duration_ms`、`status` 及可选 `error_code`）。非管理员调用 MUST 返回 HTTP 403。

#### Scenario: 审计接口返回每步耗时明细
- **WHEN** 管理员请求 `GET /api/v1/admin/audit/traces` 查看已完成的一轮问数记录
- **THEN** 返回的记录包含非空 `spans_json` 数组，展示语义检索、LLM 调用与 SQL 执行各自耗时
