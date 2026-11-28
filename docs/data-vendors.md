# 数据供应商对比（选片用）

2026-11-28 查的，三家都只看了官方公开页面，**没有注册账号、没有调过任何接口**。所以这是“文档上写了什么”，不是“实际返回什么”。选定一家后，要用试用账号把字段逐项核对一遍，再写适配器（SPEC 的 M3 第 2 步）。

怎么查的：大部分内容由一个调研子任务读官方文档后整理，我没有逐条复核；其中 Kalodata 服务条款第 14.6 节（AI 限制）我自己打开官方页面核对过原文。三家的宠物类目编号都没查，要调各自的类目接口才知道。

## 结论

- **FastMoss 最合适先试**：一个接口覆盖需要的 13 个视频字段里的 12 个（只缺语言），按次付费，起步成本最低。
- **EchoTik 字段也全，还提供视频文件的下载地址**，但每页最多 10 条、月费 139 美元起。
- **Kalodata 不建议**：条款明确禁止把数据交给 AI 模型，也禁止建可长期复用的数据库，而这套系统正是“入库 + 交给模型打分”。除非另签企业协议。

需要你决定选哪家。选 FastMoss 的话，下一步是你去申请试用（要登录后填表），把密钥写进 `.env` 的 `SOURCE_API_KEY`，我来核对字段、写适配器。

## 需要的字段，各家文档里有没有

FastMoss 取自 `POST /video/v1/search`，Kalodata 取自 `POST /tiktok/video/rank`（注明“详情”的来自 `/tiktok/video/detail`），EchoTik 取自 `GET /api/v3/echotik/video/ranklist`。“未见”是指文档里没找到，不代表接口一定没有。

| 字段 | FastMoss | Kalodata | EchoTik |
| --- | --- | --- | --- |
| 视频链接 | `video_url` | 未见（有 `video_id`） | 未见（有 `video_id`） |
| 作者账号 | `creator.unique_id` | `belonged_creator_handle` | `unique_id` |
| 文案 | `desc` | `video_title` | `video_desc` |
| 语言 | 未见 | 未见 | 榜单未见 |
| 时长 | `duration` | 榜单未见；详情 `duration` | `duration`（单位没写） |
| 发布时间 | `publish_time` | `publish_date` | `create_time` |
| 封面 | `cover` | 未见 | `reflow_cover` |
| 播放 | `play_count` | `views`（所选时间段内的，不是累计） | `total_views_cnt` |
| 点赞 | `digg_count` | `digg_count` | `total_digg_cnt` |
| 评论 | `comment_count` | `comment_count` | `total_comments_cnt` |
| 分享 | `share_count` | `share_count` | `total_shares_cnt` |
| 挂的商品 | `product_info[].product_id` / `title` | 未见（详情只有 `product_number`） | `video_products`；另有 `/video/product/list` |
| 视频销量 | `units_sold`（没写是累计还是区间） | 榜单未见；详情 `sales_volumn` | `total_video_sale_cnt`（预估值） |

三家都没有“语言”字段。粗筛里“只留英语”这一条，接真供应商后要么靠地区筛选（只取美国区）近似，要么让模型在打分时顺带判断。现在的粗筛对“没给语言”的视频是放行的。

## FastMoss

- **文档**：<https://developers.fastmoss.com/api/docs/guide/quickStart>，公开。
- **认证**：请求头 `Authorization: Bearer <client_secret>`，地址 `https://openapi.fastmoss.com`，全部是 POST。
- **两个榜单**：没有专门的榜单接口，用视频搜索加排序实现。
  - 筛选：`filter.region`、`filter.product_category_id`、`filter.create_time_range{min,max}`、`filter.is_ecommerce`。
  - 排序：`orderby` 里按 `units_sold` 或 `play_count`。
  - 每页最多 100 条，`page × pagesize` 不超过 5000。
- **达人**：`POST /creator/v1/search`，有粉丝数（`creator.follower_count`）和平均播放（`video_avg_play_count`）。是否带货达人只能作为筛选条件，返回里没有这个字段。邮箱在 REST 文档里没找到。
- **视频文件下载地址**：没找到，`video_url` 是 TikTok 页面地址。
- **价格**：<https://developers.fastmoss.com/api/pricing>。视频搜索 0.01 美元一次，达人搜索 0.02 美元一次；一页超过 10 条按 `ceil(pagesize/10)` 倍计。按每天两个榜单各取 100 条算，一天约 0.2 美元。
- **试用**：要登录后填申请表，额度没公开。
- **条款**：没找到公开的服务条款页，数据能怎么用没法核实，申请试用时要问清。

## EchoTik

- **文档**：<https://opendocs.echotik.live>，公开。
- **认证**：HTTP Basic，地址 `https://open.echotik.live/api/v3`。
- **榜单**：`GET /api/v3/echotik/video/ranklist`，`video_rank_field` 取 1 是播放榜、取 2 是视频销量榜，`rank_type` 取日 / 周 / 月。每页最多 10 条。没有“发布时间”筛选，要自己按 `create_time` 过滤。
- **达人**：`GET /api/v3/echotik/influencer/detail`，有粉丝数（`total_followers_cnt`）、邮箱（`contact_email`）、带货标记（`sales_flag`）。
- **视频文件下载地址**：有，`GET /api/v3/realtime/video/download-url`。
- **价格**：<https://echotik.live/api-service>。Basic 每月 139 美元（10 万次），Pro 每月 659 美元（50 万次）。免费试用额度页面上两处写法不一致（一处 100 次，一处 3 天 50 次）。
- **数据时效**：离线接口是 T+1。
- **条款**：只找到隐私政策，没找到数据使用条款。

## Kalodata

- **文档**：<https://www.kalodata.com/open-center/docs>，公开。
- **认证**：请求头 `secret-key`，地址 `https://www.kalodata.com/openapi/v1`。
- **榜单**：`POST /tiktok/video/rank`，可以按 `publish_date_range` 筛发布时间。能确认按销售额（`revenue`）和播放（`views`）排，按销量排不能确认。
- **达人**：`POST /tiktok/creator/detail`，有粉丝数、邮箱（`creator_contact_email`）、联盟身份（`creator_status`）。
- **视频文件下载地址**：有，`POST /tiktok/video/url`，地址 5 分钟过期。
- **价格**：<https://www.kalodata.com/open-center/pricing>，按积分计，没看到接口的免费试用。
- **条款**（<https://www.kalodata.com/terms-of-service>，2026-04-16 版）：
  - 第 14.6 节：不得把数据用于任何 AI、机器学习或生成式 AI 系统（包括大语言模型），不得通过提示词、接口等方式把数据提供给这类系统。例外只有另签企业协议。**这一条我自己核对过原文。**
  - 第 14.4 节：不得用数据建数据库、数据仓库、分析平台。
  - 第 14.3 节：接入内部系统属于“企业用例”，要另签企业协议。

## 和自动下载的关系

`download.mode: auto` 的下载方式还没定（见 `app/sources/auto_download.py`）。三家里 EchoTik 和 Kalodata 的文档写了视频文件的下载地址接口，FastMoss 没找到。如果选 FastMoss，自动下载就只剩“用第三方工具直接从 TikTok 抓”这一条路，那是非官方途径，要不要做由你定；不做的话继续手动把文件放进 `data/inbox/`。
