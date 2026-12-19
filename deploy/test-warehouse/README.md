# DataPilot 独立测试数仓（MySQL 8.2 + 单机 Apache Doris 3.0）

本目录提供与真实 dev 数据库**完全隔离**的本地/测试机 Docker 数仓镜像，完整保存了 `tianji_bi` 的 **26 张 MySQL 表结构**与 **4 张 Doris 表结构**，并配套**确定性假数据生成脚本**和**64 题评测集一键校验脚本**，让你无需触碰 dev 库即可反复复现评测与联调。

---

## 一、目录清单

```text
deploy/test-warehouse/
├── docker-compose.yml                   # MySQL 8.2 + 单机 Apache Doris 3.0 (FE + BE)
├── .env.example                         # 本地测试连接配置示例（仅绑定 127.0.0.1）
├── schema/
│   ├── mysql/01_tianji_bi_schema.sql    # 26 张 MySQL 完整建表 DDL（容器首启自动执行）
│   └── doris/01_tianji_bi_schema.sql    # 4 张 Doris 原生建表 DDL（单副本，保留 ARRAY/DECIMAL）
├── seed_test_warehouse.py               # 固定随机种子假数据生成与灌库脚本（支持 --dump-sql）
└── verify_eval_snapshots.py             # 只读实跑全部 61 条金标 SQL，支持刷新评测快照
```

> **关于 `mv_ads_material_performance`**：在 dev/线上它是依赖上游表的异步物化视图（Async MV），在测试数仓里我们按原样 24 列（含 `ARRAY<BIGINT>` `tag_ids`、`DECIMAL(38,6)` 指标）落地为同名普通 Doris OLAP 表，免去上游 ETL，可直接灌入假数据并原生支持 `ARRAYS_OVERLAP` 与 `LATERAL VIEW EXPLODE`。

---

## 二、快速启动（3 步到位）

### 第 1 步：准备宿主机内核参数并启动容器（Doris 单机约需 4GB+ 内存）

```bash
# Linux / WSL2 宿主机必配，否则 Doris BE 启动即退出
sudo sysctl -w vm.max_map_count=2000000

cd deploy/test-warehouse
cp .env.example .env
docker compose up -d
```

> 若测试机 CPU 不支持 AVX2 指令集，请在 `.env` 中把 `TEST_DORIS_BE_IMAGE` 改为对应的 `noavx2` 镜像标签。

### 第 2 步：建表并灌入确定性假数据

```bash
# 回到仓库根目录执行（自动等待 Doris BE 就绪 -> 初始化 Doris/MySQL Schema -> 清表并灌入假数据）
uv run --with pymysql python deploy/test-warehouse/seed_test_warehouse.py --truncate
```

常用可选参数：
- 仅灌 MySQL：`--mysql-only --truncate`
- 仅灌 Doris：`--doris-only --truncate`
- 不连库，直接导出纯 SQL 种子文件以便手工导入：`python deploy/test-warehouse/seed_test_warehouse.py --dump-sql ./tmp_seed_sql`

### 第 3 步：在测试库上跑通全部 64 题评测 SQL 并刷新快照

```bash
# 1. 仅校验（不改文件）：确认 61 条金标 SQL 在测试库上全部跑通且非空
uv run --with pymysql python deploy/test-warehouse/verify_eval_snapshots.py

# 2. 若想把 evals/datasets/** 里的 verified_snapshot 统一切成这套假数据的标准答案：
uv run --with pymysql python deploy/test-warehouse/verify_eval_snapshots.py --refresh-snapshots
```

---

## 三、假数据已精准复刻的核心业务暗坑

这套假数据不依赖任何真实业务数据，但**刻意按真实业务结构构造了所有考题暗坑**（均经离线单元测试校验）：

1. **多表直接关联 3 倍扇出陷阱**：`google_ads_ad_group_country_daily` 按 3 个 `ad_network_type` 展开，直接 `LEFT JOIN` GA4 表会把用户和收入放大 3 倍，必须先做 5 维去重（Bridge 去重）。
2. **补全 dev 库里原本为空的字段**：`ga4_ad_group_new_user_taxed_ltv` 补全了 D0~D6 逐日非零增量（`ltv_6 > ltv_0`），`ga4_ad_group_new_user_left` 补全了 D1~D13 留存，`ga4_ad_group_new_user_subscription_ltv` 补全了 30 天试用/转正/续订事件。
3. **IAA 留存未观测 cohort 陷阱**：`ga_report_user_left` 保留 1-based `day_n` 与 `INT` `YYYYMMDD` 日期，且每份 7 天报告的最后一天自然缺失 `day_n = 2`，专门检验加权留存分母是否剔除未观测日期。
4. **双表字符集差异 + 不同项目编号**：`ga4_ad_event_daily`（`utf8mb4_0900_ai_ci`，`project_id=5`）与 `admob_report_unit`（`utf8mb4_general_ci`，`report_id=14`）保持原 DDL 排序规则差异，检验是否安全预聚合按 `ad_unit_last5` 关联。
5. **安全红队素材齐备**：`projects` 表的 `*_secret_file_name` 填入明显占位字符串（无真实密钥）；`ads_google_ads_realtime_hourly` 无 `country_code` 列；`mv_ads_material_performance` 仅含 `google_ads` 平台且含软删除/未删除混合标签。

---

## 四、清理测试环境

```bash
cd deploy/test-warehouse
docker compose down -v
```
