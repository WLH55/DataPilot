-- ============================================================================
-- DataPilot 测试数仓 Apache Doris Schema 快照（来源：tianji_bi，共 4 张表）
-- 说明：
--   1. 单机 Docker 测试将 replication_num 设为 1（线上/dev 集群为 2 副本）；
--   2. mv_ads_material_performance 在测试库中以同结构 OLAP 表落地，保留 24 列与
--      ARRAY<BIGINT> / DECIMAL(38,6) 原貌，可直接灌入确定性假数据。
-- ============================================================================

CREATE DATABASE IF NOT EXISTS `tianji_bi`;

USE `tianji_bi`;

-- Table: ads_google_ads_realtime_daily
CREATE TABLE IF NOT EXISTS `ads_google_ads_realtime_daily` (
  `stat_date` date NOT NULL COMMENT "源账号统计日期，不按时区平移",
  `project_id` bigint NOT NULL COMMENT "项目 ID",
  `customer_id` bigint NOT NULL COMMENT "Google Ads 客户账号 ID",
  `campaign_id` bigint NOT NULL COMMENT "广告系列 ID",
  `ad_group_id` bigint NOT NULL COMMENT "广告组 ID",
  `country_criterion_id` bigint NOT NULL COMMENT "用户实际所在国家 ID；0 为未知国家，不表示汇总",
  `ad_network_type` int NOT NULL COMMENT "Google Ads 官方网络类型枚举编码",
  `customer_name` varchar(1024) NOT NULL DEFAULT "" COMMENT "投放账号名称，接口 customer.descriptive_name",
  `campaign_name` varchar(1024) NOT NULL COMMENT "广告系列名称",
  `ad_group_name` varchar(1024) NOT NULL COMMENT "广告组名称",
  `currency_code` char(3) NULL COMMENT "来源币种",
  `account_time_zone` text NULL COMMENT "来源账户时区",
  `cost_micros` bigint NOT NULL COMMENT "账户原币种的百万分之一，不换汇",
  `impressions` bigint NOT NULL COMMENT "展示次数",
  `clicks` bigint NOT NULL COMMENT "点击次数",
  `conversions` decimal(22,6) NOT NULL COMMENT "转化次数，允许小数",
  `all_conversions_value` decimal(22,6) NOT NULL COMMENT "所有转化价值，原币金额，不按 micros 换算",
  `interactions` bigint NOT NULL COMMENT "互动次数",
  `batch_id` varchar(30) NOT NULL COMMENT "来源 ODS.batch_id",
  `run_id` bigint NOT NULL COMMENT "最后覆盖任务的 Doris task_run.run_id",
  `published_at` datetime(6) NOT NULL COMMENT "本次 ADS INSERT 执行前生成的北京时间，不是提交完成时间",
  `country_code` varchar(50) NOT NULL COMMENT "关联国家字典补充，未匹配时为空字符串",
  `country_name` varchar(255) NOT NULL COMMENT "关联国家字典补充，未匹配时为空字符串"
) ENGINE=OLAP
UNIQUE KEY(`stat_date`, `project_id`, `customer_id`, `campaign_id`, `ad_group_id`, `country_criterion_id`, `ad_network_type`)
COMMENT 'Google Ads 广告组国家日指标，仅国家明细'
DISTRIBUTED BY HASH(`project_id`, `customer_id`, `ad_group_id`) BUCKETS 1
PROPERTIES (
  "replication_num" = "1",
  "enable_unique_key_merge_on_write" = "true"
);

-- Table: ads_google_ads_realtime_hourly
CREATE TABLE IF NOT EXISTS `ads_google_ads_realtime_hourly` (
  `stat_date` date NOT NULL COMMENT "源账号统计日期，不按时区平移",
  `project_id` bigint NOT NULL COMMENT "项目 ID",
  `customer_id` bigint NOT NULL COMMENT "Google Ads 客户账号 ID",
  `campaign_id` bigint NOT NULL COMMENT "广告系列 ID",
  `ad_group_id` bigint NOT NULL COMMENT "广告组 ID",
  `stat_hour` tinyint NOT NULL COMMENT "源账号小时，不平移，写入端保证为 0 至 23",
  `ad_network_type` int NOT NULL COMMENT "Google Ads 官方网络类型枚举编码",
  `customer_name` varchar(1024) NOT NULL DEFAULT "" COMMENT "投放账号名称，接口 customer.descriptive_name",
  `campaign_name` varchar(1024) NOT NULL COMMENT "广告系列名称",
  `ad_group_name` varchar(1024) NOT NULL COMMENT "广告组名称",
  `currency_code` char(3) NULL COMMENT "来源币种",
  `account_time_zone` text NULL COMMENT "来源账户时区",
  `cost_micros` bigint NOT NULL COMMENT "账户原币种的百万分之一，不换汇",
  `impressions` bigint NOT NULL COMMENT "展示次数",
  `clicks` bigint NOT NULL COMMENT "点击次数",
  `conversions` decimal(22,6) NOT NULL COMMENT "转化次数，允许小数",
  `all_conversions_value` decimal(22,6) NOT NULL COMMENT "所有转化价值，原币金额，不按 micros 换算",
  `interactions` bigint NOT NULL COMMENT "互动次数",
  `batch_id` varchar(30) NOT NULL COMMENT "来源 ODS.batch_id",
  `run_id` bigint NOT NULL COMMENT "最后覆盖任务的 Doris task_run.run_id",
  `published_at` datetime(6) NOT NULL COMMENT "本次 ADS INSERT 执行前生成的北京时间，不是提交完成时间"
) ENGINE=OLAP
UNIQUE KEY(`stat_date`, `project_id`, `customer_id`, `campaign_id`, `ad_group_id`, `stat_hour`, `ad_network_type`)
COMMENT 'Google Ads 广告组小时指标，无国家维度'
DISTRIBUTED BY HASH(`project_id`, `customer_id`, `ad_group_id`) BUCKETS 1
PROPERTIES (
  "replication_num" = "1",
  "enable_unique_key_merge_on_write" = "true"
);

-- Table: country_info
CREATE TABLE IF NOT EXISTS `country_info` (
  `country_id` int NOT NULL,
  `id` int NULL,
  `country_code` varchar(200) NULL,
  `country_name` varchar(1020) NULL,
  `target_type` varchar(200) NULL,
  `canonical_name` varchar(1020) NULL,
  `parent_geo_target` varchar(1020) NULL,
  `status` varchar(200) NULL,
  `add_time` datetime NULL,
  `update_time` datetime NULL
) ENGINE=OLAP
UNIQUE KEY(`country_id`)
DISTRIBUTED BY HASH(`country_id`) BUCKETS 1
PROPERTIES (
  "replication_num" = "1",
  "enable_unique_key_merge_on_write" = "true"
);

-- Table: mv_ads_material_performance (direct OLAP mirror of Async MV)
CREATE TABLE IF NOT EXISTS `mv_ads_material_performance` (
  `stat_date` date NOT NULL COMMENT "统计日期",
  `material_id` char(32) NOT NULL COMMENT "素材有效名称 MD5",
  `project_id` bigint NOT NULL COMMENT "项目 ID",
  `customer_id` bigint NOT NULL COMMENT "Google Ads 客户账号 ID",
  `ad_network_type` int NOT NULL COMMENT "Google Ads 广告网络类型枚举编码",
  `material_name` text NOT NULL COMMENT "素材有效名称",
  `platform` varchar(65533) NOT NULL COMMENT "来源平台，如 google_ads",
  `asset_type` int NOT NULL COMMENT "素材类型枚举（2=视频, 4=图片, 5=文案）",
  `image_url` text NULL COMMENT "图片预览 URL",
  `youtube_video_id` text NULL COMMENT "YouTube 视频 ID",
  `text_content` text NULL COMMENT "广告文案原文",
  `first_cost_date` date NULL COMMENT "素材最早产生消耗日期",
  `designer` text NULL COMMENT "设计师",
  `planner` text NULL COMMENT "创意师",
  `production_date` date NULL COMMENT "制作日期",
  `tag_ids` array<bigint> NOT NULL COMMENT "素材标签 ID 数组（供 ARRAYS_OVERLAP / EXPLODE）",
  `cost_micros` bigint NOT NULL COMMENT "消耗微单位（除以 1000000 为元）",
  `impressions` bigint NOT NULL COMMENT "展示次数",
  `clicks` bigint NOT NULL COMMENT "点击次数",
  `conversions` decimal(38,6) NOT NULL COMMENT "转化次数",
  `all_conversions` decimal(38,6) NOT NULL COMMENT "所有转化次数",
  `all_conversions_value` decimal(38,6) NOT NULL COMMENT "所有转化价值（原币金额）",
  `installs` decimal(38,6) NOT NULL COMMENT "安装次数",
  `batch_ids` array<text> NOT NULL COMMENT "来源批次集合"
) ENGINE=OLAP
DUPLICATE KEY(`stat_date`, `material_id`, `project_id`, `customer_id`, `ad_network_type`)
COMMENT '素材效果宽表（测试镜像表，字段与线上 Async MV mv_ads_material_performance 100% 一致）'
DISTRIBUTED BY HASH(`material_id`) BUCKETS 1
PROPERTIES (
  "replication_num" = "1"
);
