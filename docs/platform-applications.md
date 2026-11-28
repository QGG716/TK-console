# 平台应用申请：要点与用途说明草稿

两个应用都要等平台审核，所以尽早提交：TikTok for Developers 应用（发布用，M4），TikTok Shop Partner Center 应用（带货直发和联盟邀约用，M4、M5）。

> **先看这一条。** 2026-11-28 我读了 TikTok for Developers 的官方文档，有两处和 SPEC 的假设不一样，都影响 M4 的发布设计，需要你先拿主意（见文末“需要你决定的事”）：
>
> 1. **L1（推到收件箱）也要过审。** 官方上传指南写明应用须已获 `video.upload` 权限的审核通过，不是加上 scope 就能用。
> 2. **自用工具被明确列为不可接受。** Content Sharing Guidelines 把“帮你或你的团队上传内容到自己管理的账号的工具”列为 Not acceptable；应用审核指南写着 “Apps must not be for private or personal use.”
>
> 也就是说，照实填写的话，这个应用很可能过不了审，L1 和 L2 都拿不到。下面的草稿是照实写的，我不建议为了过审把它包装成面向公众的产品。

## M4 实现时核对到的（2026-11-28，官方文档）

M4 写发布代码时又读了一遍官方文档，下面几条和之前的理解不同或是新确认的，代码按这些写：

- **授权方式用“桌面应用”（Login Kit for Desktop）**。操作台跑在本机，桌面应用的回调地址只允许 `localhost` 或 `127.0.0.1`，可以是 `http`，必须带端口，正好合用。桌面应用必须带 PKCE，而且 TikTok 的 `code_challenge` 是 `code_verifier` 的 SHA256 的**十六进制**写法，不是通常的 base64url。
- **访问令牌只有 2 小时，刷新令牌 180 天**，而且刷新令牌每次刷新都会换一个新的，旧的立即作废。（SPEC 和我原来的印象是 24 小时 / 一年。）
- **推到收件箱**：`POST /v2/post/publish/inbox/video/init/`，每个令牌每分钟 6 次；24 小时内最多 5 条待处理，超了返回 `spam_risk_too_many_pending_share`。
- **分片规则**：每片 5–64 MB，最后一片可以到 128 MB；不到 5 MB 的必须整个传；片数是文件大小除以片大小向下取整；按顺序上传。
- **状态**：`PROCESSING_UPLOAD` → `SEND_TO_USER_INBOX`（到收件箱）→ `PUBLISH_COMPLETE`（使用者从收件箱发出去了）；直发是处理完直接 `PUBLISH_COMPLETE`。
- **直发的确认页**：官方的 Content Sharing Guidelines 要求显示账号昵称、可见范围不设默认值、互动选项默认不勾、商业内容披露开关及其提示文字、发布前的同意声明、内容预览。M4 的发布确认页逐条照做了。
- **没核对的**：TikTok Shop Partner Center 的带货视频接口（L3）。应用没有、权限没批，没法核实账号能否授权，所以 L3 没有实现。

## 在沙盒里联调（L1）

不用提交审核就能做，但要你自己建应用：

1. 在 TikTok for Developers 建一个应用，平台选 **Desktop**。
2. 加上 Login Kit 和 Content Posting API 两个产品，scope 要 `user.info.basic`、`video.upload`（想试直发再加 `video.publish`）。
3. 在 Login Kit 的配置里登记回调地址，两条都加上：
   - `http://127.0.0.1:8000/publish/tiktok/callback/`
   - `http://localhost:8000/publish/tiktok/callback/`
4. 建一个沙盒，把你自己的测试账号加进去。
5. 把沙盒的 client key 和 client secret 写进 `.env`，然后照 README 的“发布”一节操作。

沙盒里能不能推到收件箱，官方页面没说清，要实际试一次才知道。试的结果告诉我，不行的话报错信息一起发来。

## 一、TikTok for Developers 应用

### 审核表单要填的内容

来自官方 App Review Guidelines（页面更新于 2026-08-04）。页面没有给字数限制，以提交时页面上的实际字段为准。

| 项目 | 要求 |
| --- | --- |
| 应用名称 | 自定义的品牌名，会显示在授权页上。不能带 “TikTok” 等平台名，不能是功能描述（官方举的反例是 “Video Content Analytics Uploader”） |
| 应用图标 | 清晰，与名称或品牌一致，不与知名品牌混淆 |
| 描述 | 说明应用做什么、怎么运作，对用户可见 |
| 网站 URL | 完整的对外官方网站，不能是落地页或登录页；隐私政策和服务条款链接要直接可见 |
| 隐私政策、服务条款 | 有效文档，挂在上面那个网站上 |
| 平台配置 | Web 应用要填有效的 redirect URI |
| Products 与 Scopes | 只申请用得到的；多余的会拖慢审核 |
| 每个 product / scope 的用途说明 | 详细说明它在应用里怎么工作 |
| 演示视频 | 至少 1 个，最多 5 个，每个不超过 50 MB；在沙盒环境里录完整的端到端流程，申请的每个 scope 都要演示到；视频里的网站域名要和填的网站 URL 一致 |

你需要自己准备：一个品牌名、图标、一个带隐私政策和服务条款的网站、一个用于 OAuth 回调的地址。

### 申请哪些东西

- Products：Login Kit、Content Posting API
- Scopes：`user.info.basic`、`video.upload`
- `video.publish`（L2 公开直发）先不申请，等确定要做 L2 再加。

### 草稿（英文，照实写）

方括号里的换成你的品牌名。

**Description**

> [Brand] Studio is the video production console of our pet-supplies store. It edits short videos from footage we film ourselves and sends each finished video to our TikTok account's inbox as a draft, so the final review, sound selection and posting are done by a person in the TikTok app.

**Login Kit / `user.info.basic`**

> The account owner signs in with TikTok once to connect the account. We read the display name and avatar and show them on the publishing screen, so the person confirming an upload can see which account the draft will be sent to.

**Content Posting API / `video.upload`**

> After a video has been approved inside the console, the operator presses "Send to TikTok inbox" for that single video. The app uploads the file to the connected account's inbox as a draft. Nothing is posted publicly by the app: the account owner opens the inbox notification in TikTok, adds sound, enables the AI-generated content label when the video contains AI-generated shots, and posts it. Uploads are started one at a time by a person; there is no bulk or unattended posting. The app does not add watermarks, logos or promotional overlays to the video.

**演示视频要拍的内容**（沙盒环境，测试账号）

1. 打开操作台的发布队列页，画面里能看到网站域名。
2. 点“连接 TikTok 账号”，走完 TikTok 授权页，回到操作台后显示账号昵称和头像。
3. 选一条已审过的成片，点“推到收件箱”，确认。
4. 操作台显示推送结果。
5. 切到手机上的 TikTok，打开收件箱通知，看到这条草稿。

### 如果以后要申请 L2（Direct Post）

官方的 Content Sharing Guidelines 对发布界面有硬性要求，M4 会照着做：显示账号昵称、隐私选项不设默认值、商业内容披露开关、发布前用户明确同意、不加水印。未过审的应用发出的内容只能是仅自己可见，24 小时内最多 5 个用户，而且发布账号要设为私密。

### 沙盒

不用提交审核就能建，每个应用最多 5 个沙盒，每个最多加 10 个你自己的测试账号。官方写明沙盒不能用 Content Posting API 发公开视频；能不能在沙盒里推到收件箱，页面没有说清，要到 M4 实际试一下才知道。

## 二、TikTok Shop Partner Center 应用

**这一节我还没有对照官方文档核对**，下面是按 SPEC 写的草稿，表单字段和能申请的权限以 partner.tiktokshop.com 当期页面为准。M4 开工时我会核对，届时更新这一节。

提交前请你先在 Partner Center 确认两件事，都会影响 L3 和联盟邀约做不做得成：

1. 只服务自己一家店的应用能不能申请到联盟卖家接口（Affiliate Seller API）和联盟达人接口（Affiliate Creator API）。
2. 店铺绑定的官方账号能不能按“达人账号”授权带货视频发布接口。SPEC 里写了：不能的话 L3 不做，保持 L1。

### 草稿（英文，照实写）

**App purpose**

> An in-house tool for our own TikTok Shop US store in the pet-supplies category. It does two things. (1) Affiliate outreach: our staff shortlist creators, review a drafted invitation for each one, and send it individually after confirming it on screen. The tool checks the remaining invitation quota before every send and never sends in bulk or unattended. (2) Shoppable video posting: videos that we film and edit ourselves are posted with a product link to the official account bound to our shop, each one after a person approves it.

**要申请的权限**（名称以页面为准）

- 联盟卖家：搜索达人、生成定向合作链接、发送站内消息、查询邀约配额
- 联盟达人：带货视频的文件上传与发布
- 商品：读取商品列表（挂商品时选择用）

## 需要你决定的事

M4 之前定下来就行，不影响 M1 到 M3。

发布这条线，照实申请大概率拿不到 L1 和 L2。可选的路：

1. **长期用 L0**：系统把成片、标题、话题标签、要挂的商品写到 `data/outbox/`，你自己在 App 里发。零审核风险，M4 一做完就能用。
2. **照实提交试一次**：用上面的草稿提交，被拒也没有损失，只是要先准备网站和演示视频。
3. **先在沙盒里试 L1**：不提交审核，M4 时用你自己的测试账号试试收件箱推送在沙盒里能不能用；能用的话，日常就停在沙盒模式（只限你加进去的账号）。

我的建议是 1 和 3 一起：L0 作为正式做法，M4 时顺手在沙盒里验证 L1。要不要走 2 由你定。
