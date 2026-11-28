# 任务：从零搭建“TikTok 宠物带货视频流水线”

你将在当前目录从零实现一套本地系统。这条消息就是完整的规格说明。请先通读，再按第 9 节的里程碑动手。

## 0. 第一件事

把这条消息全文原样保存为 `docs/SPEC.md`。以后每次新会话，先读 `CLAUDE.md`、`docs/SPEC.md`、`docs/PROGRESS.md`，再接着做。

## 1. 背景与目标

我做跨境电商，把中国的宠物用品卖到美国，主要靠在 TikTok 上发带货短视频。我要一套跑在自己电脑上的系统，把四件事串成一条流水线：

1. **选片**：一个叫 mmu 的虚拟员工，每天从美国区宠物类视频里挑出值得学的，分成“爆款”和“带货”两类，放进收藏夹。
2. **拆解**：我选中的视频被拆成分镜：几个镜头、每个几秒、内容是什么。
3. **翻拍与发布**：我上传自己拍的素材，系统按分镜剪成新视频，我审过后发到 TikTok。
4. **达人**：我看中的创作者进达人库，一键发起建连。

使用者只有我一个人，所有操作都在“操作台”（浏览器打开的本地网页）上完成。界面文字用中文；面向美国观众的内容（口播、字幕、标题、邀约）用英文。

## 2. 不能越过的线

这些约束来自平台规则。店铺和内容账号是这门生意的本钱，一旦被判为自动化操作或非原创内容，会被限流甚至封号，所以它们优先于“全自动”。

- 不写任何驱动浏览器或模拟 App 去刷 TikTok、点赞、收藏、关注、发私信的代码；不做代理轮换、指纹伪装、验证码处理。mmu 是一个选片程序，不是一个 TikTok 账号。
- 往 TikTok 写东西（发布、邀约、站内消息）只走官方接口。
- 翻拍只学参考视频的结构（镜头节奏、钩子类型、段落划分），画面、台词、音乐都用我自己的。规划和合成两步不读参考视频文件，只读分镜 JSON；只有质检的差异化检查可以读参考视频的关键帧。
- 成片只剪我上传的实拍素材。AI 生成只作辅助：只用于不出现产品的镜头（空镜、转场、氛围画面），默认不超过成片总时长的 20%，用了就在发布时打 AI 标注。
- 任何对外发送（发布、邀约、邮件）都必须先在操作台得到我的确认，不做无人值守的群发。
- 参考视频的自动下载做成独立适配器，默认关闭，只有配置里 `download.mode: auto` 时才加载。默认模式是我手动把视频文件放进 `data/inbox/`。
- 密钥只从 `.env` 读取，不写进代码、日志或提交记录。

## 3. 技术栈

- Python 3.11+，用 uv 管理依赖
- SQLite（SQLModel），文件存在 `data/` 目录
- 操作台：FastAPI + Jinja2 + HTMX，服务端渲染，不要前端构建步骤
- 后台任务：数据库里的 `jobs` 表加一个 worker 进程，APScheduler 做定时
- 视频：ffmpeg / ffprobe、PySceneDetect（切镜头）、faster-whisper（转写）
- 模型：Anthropic API，读关键帧图片和转写文本，按 JSON 结构输出。模型名放配置，默认 `claude-sonnet-5-5`，批量打分可用 `claude-haiku-5-5`；动手时以 docs.claude.com 的当前型号列表为准
- 测试：pytest，测试视频用 ffmpeg 现场合成

所有外部依赖都放在适配层后面，每个适配层配一个不联网的假实现，保证测试和演示不依赖任何账号：`llm/`（模型）、`sources/`（候选视频数据）、`tiktok/`（发布与联盟接口）、`gen/`（AI 生成镜头）、`mail/`（邮件）。

要更换技术栈，先说明理由，等我同意。

## 4. 目录结构

```text
.
├── CLAUDE.md                # 工程约定与常用命令
├── README.md                # 怎么安装、怎么运行
├── docs/SPEC.md             # 本说明
├── docs/PROGRESS.md         # 每个里程碑的进展记录
├── pyproject.toml
├── .env.example             # 所有密钥的占位，真实的 .env 不进版本库
├── personas/mmu.yaml
├── config/settings.yaml     # 下载模式、发布级别与节奏、各项上限
├── config/qc_rules.yaml     # 质检规则清单，我以后会自己改
├── app/
│   ├── web/                 # 操作台：路由和模板
│   ├── worker.py            # 后台任务进程
│   ├── scout/               # 模块一：选片
│   ├── storyboard/          # 模块二：分镜拆解
│   ├── remake/              # 模块三：素材索引、规划、合成、质检
│   ├── publish/             # 模块三：发布队列与各级发布
│   ├── creators/            # 模块四：达人库与建连
│   ├── sources/             # 候选视频数据适配
│   ├── tiktok/              # Content Posting API 与 Shop Partner API 客户端
│   ├── gen/                 # AI 生成适配，只用于辅助镜头
│   ├── llm/                 # 模型调用与结构化输出
│   ├── mail/                # 邮件发送与回复识别
│   └── db/                  # 表定义
├── data/                    # 不进版本库
│   ├── inbox/               # 我手动投递的视频
│   ├── library/viral/       # 爆款：每条视频一个子目录
│   ├── library/commerce/    # 带货：每条视频一个子目录
│   ├── projects/            # 每次翻拍一个子目录：assets/、edit_plan.json、renders/
│   ├── outbox/              # 待手动发布的成片
│   └── app.db
└── tests/
```

每条参考视频的子目录里放 `source.mp4`、`frames/`、`transcript.json`、`storyboard.json`。

操作台六个页面：收藏夹、分镜、翻拍工作台、发布队列、达人库、设置。

## 5. 四个模块的规格

### 5.1 模块一：mmu 选片

mmu 是一个带人设的选片程序。她的“洛杉矶”体现在三处：只看美国区数据、按洛杉矶时区作息、用美国养宠人的口味打分。人设是配置文件，改它就能改口味：

```yaml
# personas/mmu.yaml
name: mmu
location: Los Angeles, CA
timezone: America/Los_Angeles
language: en-US
niche: pets                 # 狗、猫、小宠
run_at: "22:30"             # 洛杉矶时间，每天一次
daily_favorites_max: 30
min_score: 70
candidate:
  days: 7                   # 只看近 7 天发布的
  min_sec: 7
  max_sec: 60
thresholds:
  commerce_min_units: 1         # 关联销量达到它算带货
  viral_min_plays: 500000       # 播放达到它算爆款
  viral_min_engagement: 0.08    # 或互动率达到它：(点赞+评论+分享)/播放
taste:                      # 每项 0–20 分，合计 100
  hook: 前 2 秒能不能让人停下来
  pet_moment: 宠物有没有可爱、搞笑或反差的瞬间
  clarity: 痛点和解决办法是否一眼看懂
  commerce_fit: 带货看产品露出是否自然；爆款看能否自然植入宠物用品
  remakeable: 普通家庭场景加一只宠物能否翻拍
```

每日流程：

1. 从数据接口取美国区、宠物用品类目、近 7 天的视频销量榜和播放榜。
2. 粗筛：只留英语、时长在范围内、没收藏过的。
3. 分类：挂了商品或数据里有关联商品且销量达标，记为“带货”；没挂商品且播放或互动率达标，记为“爆款”；两条都满足记为带货并加“爆”标记；都不满足丢弃。
4. 打分：把封面、文案、数据（有本地文件时再加关键帧和口播转写）交给模型，以 mmu 为系统人设，按 `taste` 给五项分数，再写一句中文的收藏理由，口吻是 mmu 本人。
5. 收藏：达到 `min_score` 的按分数从高到低取前 `daily_favorites_max` 条入库，记录链接、作者、数据快照、分类、分数、理由。
6. 保存到本地：`manual` 模式下收藏先以“链接 + 封面 + 数据”入库，等我把文件放进 `data/inbox/` 再配对补全。
7. 收藏夹页首页显示“mmu 今天收藏了几条、各自为什么”。

我在收藏夹里改过的分类要记录下来，下次打分时作为样例附进提示。收藏夹页还要有手动入口：贴链接或拖文件，直接收藏一条。

数据来源是第三方的 TikTok Shop 数据接口，候选有 FastMoss（提供 REST API、MCP、命令行，developers.fastmoss.com）、Kalodata、EchoTik。用哪家还没定。`sources/` 定义三个方法：取候选列表、取单条视频、取创作者。先做 `manual` 和假实现。

### 5.2 模块二：分镜拆解

输入一条本地视频，输出分镜：共几个镜头、每个几秒、画面是什么、说了什么、屏幕上写了什么，以及整条视频的结构。

流程：ffprobe 读元数据并转 30fps 代理文件 → PySceneDetect 切镜头，短于 0.3 秒的碎片并入相邻镜头 → 每个镜头抽首、中、尾 3 帧 → faster-whisper 出词级时间戳并按时间归到镜头 → 模型逐镜头填字段 → 模型通读全部镜头，给出钩子类型、段落划分、节奏 → 我在分镜页可以合并或拆分镜头、改描述，保存为新版本。

每个镜头的字段：

| 字段 | 含义 |
| --- | --- |
| `index` `start` `end` `duration` | 序号与起止秒数 |
| `shot_size` | 景别：特写 / 中景 / 全景 |
| `camera` | 运镜：固定 / 手持跟拍 / 推近等 |
| `subject_action` | 主体与动作 |
| `on_screen_text` | 画面文字 |
| `speech` | 口播或对白 |
| `audio` | 音乐与音效 |
| `role` | 在结构里的作用：hook / problem / demo / proof / cta |
| `product_visible` | 产品是否出镜 |
| `remake_note` | 翻拍要点 |

分镜页：顶部是总镜头数、总时长、平均镜头时长和结构摘要；每个镜头一行，左边缩略图，右边字段。支持导出 Markdown，方便我发给拍摄的人当脚本。

### 5.3 模块三：翻拍

我上传实拍素材（人 + 宠物 + 产品，不是商品图），选一份分镜，系统出一条 9:16 成片和配套文案。

1. **建项目**：分镜页点“用它翻拍”，选分镜版本，填产品名和三条卖点。
2. **素材入库**：上传到项目的 `assets/`，切镜头、抽帧，模型给每个片段打标签：谁在画面里、在做什么、产品是否出镜、画质如何。
3. **规划**：规划器读分镜和片段标签，为每个镜头选一段素材，给出入点、出点、变速和裁切，写成 `edit_plan.json`。
4. **缺口**：没有合适素材的镜头分两种。产品出镜的只进补拍清单，写明拍什么、多长、什么机位。不出现产品的可以由 `gen/` 生成来补，记 `origin: ai`。AI 镜头占比超过上限、或缺口超过三成时，不出片，先让我补拍。
5. **文案**：按分镜结构重写英文口播、字幕、标题、话题标签，不沿用参考视频的句子。
6. **声音**：用我上传的真人录音；没有录音时只上字幕，保留素材原声。默认不用 AI 配音，不配乐（音乐在 App 里发布时选）。
7. **合成**：ffmpeg 按 `edit_plan.json` 剪辑、统一色调、烧字幕、混音、响度归一，导出 1080×1920、30fps、H.264 + AAC 的 MP4。
8. **质检**，三项：
   - 技术项：时长、分辨率、响度、黑帧、字幕是否出安全区。
   - 差异化项：成片与参考视频关键帧的感知哈希相似度、文案重合度都要低于阈值。
   - 规则项：模型对照 `config/qc_rules.yaml` 逐条检查。
9. **审片**：翻拍工作台并排显示参考分镜和成片，列出质检结果、AI 镜头标记、补拍清单。我点通过就生成发布任务；我打回并写意见，就带着意见重新规划出一版。

`config/qc_rules.yaml` 的初始内容（美国站带货短视频的要求，多数来自第三方对官方政策的转述，规则更新很快，所以做成可配置）：

- 真实场景拍摄，有人出镜，有镜头运动
- 至少 3 秒动态内容，不能全程静态图或循环画面
- 产品多角度展示
- AI 内容不得展示产品做不到的效果、数量或套装内容、尺寸、兼容性
- 含 AI 生成或大幅编辑的内容必须披露
- 不得逐步照搬他人视频，不得用剪辑手法伪装非原创
- 宣称的功效和折扣必须与商品详情页一致

### 5.4 模块三：发布

发布分四级，在设置页按账号逐级打开。

| 级别 | 做法 | 前提 |
| --- | --- | --- |
| L0 手动 | 成片、标题、话题标签、要挂的商品写到 `data/outbox/<日期>/`，我自己发，回操作台点“已手动发布” | 无 |
| L1 草稿箱 | 用上传接口把成片推到账号收件箱，我在 App 里点通知，选音乐、挂商品、含 AI 镜头时打开 AI 标注，然后发布 | 开发者应用有 `video.upload` 权限 |
| L2 公开直发 | Direct Post 直接发布，只用于不挂车的内容 | 开发者应用通过审核 |
| L3 带货直发 | 带货视频接口带商品发布 | TikTok Shop Partner Center 应用获批 |

我在 2026-11-28 核对到的平台信息，实现前以官方文档当期版本为准：

- **L1**：`POST /v2/post/publish/inbox/video/init/`，scope `video.upload`。24 小时内最多 5 条待处理。
- **L2**：`POST /v2/post/publish/video/init/`，scope `video.publish`。字段有 `privacy_level`、`title`、`is_aigc`、`brand_organic_toggle` 等，没有挂商品和选音乐的字段。未过审的应用只能发仅自己可见的视频，每 24 小时最多 5 个用户；过审后每个账号每天约 15 条；每个令牌每分钟 6 次请求。审核会检查发布界面：显示账号昵称、隐私选项不设默认值、商业内容披露开关、发布前用户明确同意。自用工具可能过不了审，过不了就长期停在 L1。
- **联调**：沙盒模式不用提交审核，最多加 10 个自有测试账号，不能发公开视频。
- **L3**：在 partner.tiktokshop.com 的联盟达人接口（Affiliate Creator API）下，先上传文件再发布，按达人账号授权。参考路径（来自第三方梳理，需核对）：`/affiliate_creator/202405/shoppable_videos/files/upload`、`/affiliate_creator/202405/shoppable_videos/post`。先核实店铺绑定的官方账号能否这样授权；不能就保持 L1 并告诉我。
- **节奏**：美国站对带货内容有日上限，一般每天最多 30 条带货短视频，新的官方店铺号或营销号在至少 30 天的起步期内每天最多 3 条。调度器默认每个账号每天 2 条，排在洛杉矶时间傍晚，数值在设置页可改。

每条发布任务记录状态并轮询结果，失败自动重试，仍失败就在操作台提示我。

### 5.5 模块四：达人库与建连

我在任何一条视频上点“加入达人库”，系统建档、补资料、选渠道、写好邀约，我点确认才发。

档案字段：账号名、主页链接、粉丝数、近 30 天平均播放、内容标签、是否 TikTok Shop 联盟达人、公开的商务邮箱、来源视频、我的备注、状态、下次跟进日期。

状态：待联系 → 已邀约 → 已回复 → 已寄样 → 已出片 → 长期合作，任何一步都能标为“不合适”。

渠道按顺序选第一条可用的：

1. **TikTok Shop 联盟邀约**，对象是已是联盟达人的创作者。用联盟卖家接口（Affiliate Seller API）搜索达人、生成定向合作链接（商品、佣金、样品）、发站内消息。参考路径（需核对）：`/affiliate_seller/202412/marketplace/creators/search`、`/affiliate_seller/202412/target_collaboration/links/generate`、`/affiliate_seller/202412/messages/send`。自 2026-10-09 起邀约有每周配额，新邀约每天最多 200 位，第三方工具与 Seller Center 共用配额，所以发之前要查配额，页头显示已用和剩余。
2. **邮件**，对象是主页公开了商务邮箱的人。模型参考对方最近的视频和我的产品写个性化英文邮件，经我的发件邮箱发出。邮件里写明真实发件人、实际地址和退订方式（美国 CAN-SPAM 法的要求）。
3. **手动私信**，对象是其余的人。TikTok 的企业消息接口不允许商家先发起对话，所以这一步不能自动：系统写好私信、复制到剪贴板、打开对方主页，我粘贴发送后回来点“已发送”。

其他规则：

- 粉丝不到 1,000 的素人进不了联盟计划，走邮件或手动私信，谈的是付费拍素材而不是佣金带货。模板里写清报酬、交付内容和素材授权范围。
- 准备三套邀约模板：联盟达人、付费拍素材、跟进。
- 同一个人 14 天内只触达一次，换渠道也算。
- 邮件回复由系统识别并更新状态，其他渠道由我手动标记。每天列出到期该跟进的人，并代拟跟进内容。

## 6. 数据表

| 表 | 关键字段 |
| --- | --- |
| `videos` | url、author_handle、caption、duration、posted_at、label、local_path |
| `video_metrics` | video_id、captured_at、plays、likes、comments、shares、linked_product、units_sold |
| `scout_reviews` | video_id、score、breakdown、reason、user_override |
| `storyboards` | video_id、version、json_path、edited_by_user |
| `projects` | storyboard_id、product_name、selling_points、status |
| `asset_segments` | project_id、path、start、end、tags |
| `renders` | project_id、version、path、qc_report、approved |
| `publish_jobs` | render_id、level、scheduled_at、status、remote_id |
| `creators` | handle、followers、avg_plays、is_affiliate、email、status、next_follow_up |
| `outreach` | creator_id、channel、body、sent_at、reply_at |
| `jobs` | type、payload、status、attempts、error |

## 7. 两个关键文件的结构

示例内容是虚构的，只说明结构。

`storyboard.json`，模块二的输出、模块三的输入：

```json
{
  "video_id": "v_7391",
  "duration": 21.4,
  "shot_count": 9,
  "structure": {
    "hook_type": "反差开场",
    "segments": ["hook", "problem", "demo", "proof", "cta"]
  },
  "shots": [
    {
      "index": 1, "start": 0.0, "end": 1.8, "duration": 1.8,
      "shot_size": "特写", "camera": "手持",
      "subject_action": "猫把水碗推下桌",
      "on_screen_text": "my cat hates every water bowl",
      "speech": "", "audio": "原声",
      "role": "hook", "product_visible": false,
      "remake_note": "任何捣乱瞬间都能替代"
    }
  ]
}
```

`edit_plan.json`，规划器的输出、合成的输入。`origin` 取 `footage` 或 `ai`，质检和发布据此判断要不要打 AI 标注：

```json
{
  "project_id": "p_0012",
  "storyboard": "v_7391@2",
  "timeline": [
    {
      "shot": 1, "origin": "footage", "asset": "assets/IMG_2041.mov",
      "in": 3.2, "out": 5.0, "speed": 1.0, "crop": "9:16-center",
      "text": "POV: your cat rejects bowl #4", "voiceover": null
    }
  ],
  "gaps": [
    {"shot": 4, "need": "产品特写，手持，2 秒，自然光", "fill": "reshoot"}
  ],
  "audio": {"voiceover": "vo/take1.wav", "music": null}
}
```

## 8. 配置项

`config/settings.yaml` 至少包含：`download.mode`（manual / auto，默认 manual）、`llm.model`、`remake.ai_max_ratio`（默认 0.2）、`remake.gap_max_ratio`（默认 0.3）、`publish.accounts[].level`、`publish.daily_limit`（默认 2）、`publish.window`（洛杉矶时间）、`outreach.cooldown_days`（默认 14）、各适配层用真实现还是假实现。

## 9. 里程碑：步骤与验收

按顺序做。文件名是建议写法。

### M0 脚手架

1. 用 uv 初始化工程，装 fastapi、uvicorn、jinja2、sqlmodel、apscheduler、pydantic-settings、pyyaml、httpx、pytest。检测操作系统并运行 `ffmpeg -version`，没装就停下来告诉我怎么装。
2. 按第 4 节建目录。`data/` 和 `.env` 写进 `.gitignore`，生成 `.env.example`。
3. `app/config.py` 读取 `.env`、`config/settings.yaml`、`personas/mmu.yaml`，启动时校验，缺项直接报出名字。
4. 在 `app/db/` 定义第 6 节的 11 张表，首次启动自动建库。
5. `app/worker.py` 轮询 `jobs` 表，按 `type` 分发给注册的处理函数；失败写入 `error`，每个任务最多尝试 3 次。附一个 `echo` 示例任务。
6. 操作台外壳：FastAPI 应用、基础模板、导航栏、六个空页面，首页显示任务队列各状态的数量。
7. 为五个适配层各定义接口和假实现，由配置决定用哪个。
8. 两条启动命令：一条起操作台，一条起 worker。
9. 测试：配置加载、建库、`echo` 任务从入队到完成、六个页面都返回 200。
10. 写 `CLAUDE.md`、`README.md`、`docs/PROGRESS.md`，初始化 git，提交。

验收：测试全过；操作台能打开六个空页面；`echo` 任务跑到完成。

### M1 分镜拆解

1. `tests/fixtures/make_video.py` 用 ffmpeg 把几段不同画面拼成一条已知切点的视频，切点时间写在同名 JSON 里。
2. `storyboard/probe.py`：ffprobe 读元数据，转 30fps 代理文件。
3. `storyboard/shots.py`：PySceneDetect 检测边界，合并碎片，输出起止时间。先让第 1 步的视频通过边界误差测试，再往下做。
4. `storyboard/frames.py`：每个镜头抽 3 帧存到 `frames/`。
5. `storyboard/transcribe.py`：faster-whisper 出词级时间戳，写 `transcript.json`，台词归到镜头。没有人声时返回空，不报错。
6. 实现 `llm/` 的真实版本：发图片加文本，要求按给定 JSON 结构返回，用 pydantic 校验，失败重试一次。
7. `storyboard/describe.py`：逐镜头填字段，再做一次整体结构调用，合成 `storyboard.json`。
8. 把第 2 到 7 步串成 `storyboard` 任务，状态和进度写回 `jobs`。
9. 操作台加手动导入：上传一个 MP4 直接入库并触发拆解。
10. 分镜页：摘要、镜头列表、合并、拆分、改字段、存新版本、导出 Markdown。
11. 测试：边界误差、碎片合并、假模型下端到端产出能通过校验的 `storyboard.json`。

验收：合成测试视频的镜头边界误差不超过 0.2 秒；任意本地 MP4 能出完整分镜表并可人工修改。

### M2 翻拍引擎

1. 建项目的入口和页面。
2. 素材入库：复用 M1 的切镜头和抽帧，打标签，写 `asset_segments`。
3. `remake/plan.py`：输出 `edit_plan.json` 并校验。每个镜头要么配到素材，要么进缺口；产品出镜的缺口只能标为补拍。
4. `gen/`：只处理标为可生成的缺口。动手前先算占比，超限就不生成、不出片。真实供应商没定之前只做接口和假实现。
5. `remake/copy.py`：重写口播、字幕、标题、话题标签，算出与参考台词的重合度。
6. `remake/render.py`：裁切、变速、缩放成 9:16、拼接、烧字幕、混音、响度归一，导出到 `renders/`。
7. `remake/qc.py`：技术项、差异化项、规则项，结果写进 `qc_report`。
8. 审片页：并排对比、质检结果、AI 镜头标记、补拍清单、通过与打回。
9. 测试：合成素材跑通规划到合成；把参考视频当素材时差异化检查失败；AI 占比超限时拒绝出片；缺口超过三成时不出片。

验收：给一份分镜和约 10 段素材，产出可播放的 1080×1920 成片、`edit_plan.json` 和补拍清单；上面四条测试都成立。

### M3 mmu 选片

1. `sources/` 三个方法定稿，完成 `manual` 和假实现。
2. 接入我选定的数据供应商：先用试用账号核对视频级字段（链接、作者、播放与互动、关联商品、销量），把字段映射写进适配器。缺的字段列出来告诉我，不要猜。
3. `scout/filter.py`：粗筛与去重。
4. `scout/classify.py`：按阈值分类。
5. `scout/score.py`：人设作系统提示，返回五项分数、总分和收藏理由，附上我最近纠正过的样例。
6. 入库：写 `videos`、`video_metrics`、`scout_reviews`；`manual` 模式下与 `data/inbox/` 里的文件配对。
7. `auto` 下载适配器单独成文件，配置关闭时不加载。
8. APScheduler 按 `America/Los_Angeles` 的 `run_at` 触发，错过的那次在下次启动时补跑。
9. 收藏夹页：按日期和分类筛选，显示分数和理由，可改分类，带“拆解”和“加入达人库”按钮，带手动收藏入口。
10. 测试：假数据源下跑完一轮；阈值边界；纠正记录写入；时区换算。

验收：连续 3 天按时自动入库；每条收藏有分类、分数和理由；我改分类后有记录。

### M4 发布

1. `publish_jobs` 按“待发布、已推送、已发布、失败”流转，调度器按每日上限和时段排期。
2. L0：写 `data/outbox/`，操作台提供“已手动发布”按钮。
3. TikTok 账号的 OAuth 授权，保存并自动刷新令牌，先在沙盒里用测试账号联调。
4. L1：调上传接口推到收件箱并轮询结果，操作台列出我要在 App 里完成的事。
5. L2：应用过审后打开；发布确认页按官方的内容分享指南做；含 AI 镜头时带 `is_aigc`。
6. L3：权限获批后打开；先核实账号能否授权，再实现上传和发布两步。
7. 设置页：每个账号当前可用的最高级别、每日上限、发布时段。
8. 测试：用假 TikTok 客户端覆盖成功、限流、令牌过期、超过每日上限。

验收：L0 立即可用；L1 成片出现在测试账号收件箱；L2、L3 各自获批后成功发布一条并回写状态。

### M5 达人库与建连

1. “加入达人库”写入 `creators`，后台任务补全粉丝数、均播、内容标签。
2. 联盟接口权限获批后，用达人搜索填 `is_affiliate`；获批前留空。
3. 渠道选择器。
4. 邀约生成与三套模板。
5. 确认发送页：显示渠道和邀约全文，可修改，点确认才发，写入 `outreach`。
6. 三条渠道的实现。
7. 14 天去重和配额显示。
8. 邮件回复识别、每日跟进提醒、状态流转。
9. 测试：渠道选择、去重、配额用尽、假邮件发送。

验收：从视频一键入库；三条渠道各完成一次真实触达并留下记录；配额用量可见；去重生效。

## 10. 工作方式

1. 按 M0 到 M5 的顺序，一次只做一个里程碑。按上面的步骤直接动手，不用先向我报计划。
2. 每个里程碑结束时：跑测试，对照验收自查，更新 `README.md` 和 `docs/PROGRESS.md`（做了什么、没做什么、遗留问题），提交一次代码，然后停下来向我汇报，等我说继续。
3. 遇到下面的情况停下来问我，其余细节你自己定，在汇报里说明：
   - 某一步走不通，或与我电脑的实际环境不符
   - 需要我提供密钥、账号，或在几个选项里做选择
   - 需要偏离这份说明
   - 官方文档与这份说明不一致，而且影响设计
4. 第三方库和平台接口的调用以它们当期的官方文档为准。这份说明里的平台信息是 2026-11-28 核对的，其中不少来自第三方转述。
5. 汇报用中文，简短：做了什么、怎么验证的、下一步需要我做什么。
6. `CLAUDE.md` 里写：工程约定、常用命令、目录说明、第 2 节的摘要、以及“先读 SPEC 和 PROGRESS”的提示。

## 11. 需要我提供的东西

到用得着的那个里程碑再问我，不要一开始全问。没拿到之前先用假实现把流程做通。

- M1：Anthropic API 密钥，写进 `.env` 的 `ANTHROPIC_API_KEY`
- M2：AI 辅助镜头用哪家视频生成接口（还没定）；口播录音由我上传
- M3：数据供应商选哪家，以及它的账号
- M4：TikTok for Developers 应用的密钥、TikTok Shop 美国站店铺和发布账号、Partner Center 应用
- M5：发件邮箱

TikTok for Developers 应用和 Partner Center 应用都要等平台审核。请在 M0 的汇报里提醒我去提交，并替我起草申请时要填的用途说明。

## 12. 开始

现在开始 M0。
