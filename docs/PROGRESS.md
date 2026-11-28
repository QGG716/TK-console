# 进展记录

每个里程碑一节：做了什么、没做什么、遗留问题。最新的在最上面。

## M1 分镜拆解（2026-11-28 完成）

### 做了什么

- **测试视频**（`tests/fixtures/make_video.py`）：ffmpeg 把几段不同画面拼成已知切点的视频，切点写在同名 JSON 里。
- **拆解流程**（`app/storyboard/`）：
  - `probe.py`：ffprobe 读元数据，转 30fps 代理文件（短边不超过 720，保留音轨）。
  - `shots.py`：PySceneDetect 的 ContentDetector 找切点，短于 0.3 秒的碎片并入前一个镜头（开头的碎片并入后一个）。
  - `frames.py`：每个镜头抽首、中、尾 3 帧，首尾各往里收一两帧避开切换瞬间。
  - `transcribe.py`：faster-whisper 出词级时间戳，写 `transcript.json`，按词的中点时间归到镜头。没有音轨或基本静音时直接返回空，不加载模型。
  - `describe.py`：模型逐镜头填字段（同时处理 4 个），再通读全部镜头给出钩子类型、段落、节奏、结构摘要。
  - `pipeline.py`：串成 `storyboard` 后台任务，进度和当前步骤写回 `jobs`。
- **真实的模型适配**（`app/llm/anthropic_client.py`）：发图片加文本，用结构化输出要求按 JSON 结构返回，pydantic 校验，不合格或被截断时重试一次；接口错误转成看得懂的中文提示。
- **操作台**：分镜页可以上传视频直接入库并触发拆解，列表显示进度；详情页有摘要、镜头列表、改字段、合并、拆分、存新版本、切换版本、导出 Markdown、重新拆解。

### 怎么验证的

- `uv run pytest`：121 个测试全过（M0 的 45 个加 M1 的 76 个）。
  - 边界误差：30、25、60fps 三种源视频，切点误差都在 0.2 秒内；10 个 0.8 秒的快切全部检出；持续运动的单镜头不误切。
  - 碎片合并：真实视频里 0.2 秒的闪白被并入前一个镜头，另有规则的单元测试。
  - 端到端：假模型下从导入到任务完成，产出通过校验的 `storyboard.json`。
  - 模型适配：用真的 Anthropic SDK、把网络层换成本地假的，核对了发出的请求和各种返回的处理。
- 真机：
  - 用 Ubuntu 自带的英语语音样本合成了一条 12 秒带语音的样片，在浏览器里走完了导入 → 拆解 → 改字段 → 拆分 → 合并 → 保存为第 2 版 → 导出 Markdown。
  - 真实的 faster-whisper（small，CPU）跑通：4 段语音全部识别，并归到了正确的镜头；12 秒的视频转写约 4 秒。

### 没验证的

- **真实的 Anthropic 接口一次都没调过**，因为还没有密钥。请求格式是对着 SDK 核对的，但模型实际填出来的描述质量、耗时、费用都还不知道。
- **没有用真实的 TikTok 视频试过切镜头**。默认阈值 27 是 PySceneDetect 的推荐值；手持拍摄、快速运动的画面可能误切或漏切，到时调 `storyboard.scene_threshold`，不行再换检测器。

### SPEC 没写、我自己定的

- **口播直接用转写结果**，不让模型重写；画面文字由模型从关键帧里读。
- **合并、拆分先落在草稿里**，点“保存为新版本”才生成新版本，避免每点一次就多一个版本。页面上任何按钮都会带着全部字段一起提交，改过的内容不会因为点了合并而丢失。
- **版本文件**：`storyboard.vN.json` 一版一个文件，`storyboard.json` 是最新版的副本。
- **关键帧按时间命名**（`f_0012345.jpg`），各版本共用一个 `frames/` 目录。分镜 JSON 的每个镜头多了一个 `frames` 字段。
- **整体结构多了 `pacing`（节奏）和 `summary`（结构摘要）两个字段**；保存时“段落”按各镜头的“作用”重新生成。
- **手动导入时要选分类**（爆款 / 带货），决定文件放进 `library/viral/` 还是 `library/commerce/`。接受 .mp4、.mov、.m4v。
- **多了“重新拆解”按钮**，结果存成新版本。换成真模型后用它重拆已导入的视频。
- **多了 `proxy.mp4`**，页面上的播放器用它。
- **配置多了 `storyboard` 一节**：切镜头阈值、碎片下限、转写模型和设备。转写默认用 CPU；这台机器有 RTX 3050 Ti，但用 GPU 需要另装 cuDNN 和 cuBLAS，CPU 已经够快。
- **没有开启“模型拒绝时自动换模型”**（Anthropic 的 server-side fallback）。拆解宠物视频基本不会被拒绝；被拒绝时任务会明确报错。
- **音频解码走系统的 ffmpeg**：faster-whisper 1.2.1 自带的解码与 PyAV 19 不兼容，真跑时才发现。

### 遗留问题

1. Whisper 对静音后第一个词的起点会偏早零点几秒，切点附近的词偶尔会被归到前一个镜头，可以在分镜页手改。
2. 没有“删除视频”的功能。真机验证时导入的那条“语音样片（合成）”还留在库里（`data/library/commerce/v_0001`）。
3. 每次转写时 faster-whisper 会联网向 huggingface.co 核对一次模型版本。
4. 这台机器的 shell 里如果设了 `ANTHROPIC_BASE_URL`，SDK 会按它发请求（SDK 的标准行为）；密钥本身只用 `.env` 里的。

### 下一步

M2 翻拍引擎。需要使用者决定 AI 辅助镜头用哪家视频生成接口（没定之前只做接口和假实现）；口播录音由使用者上传。

## M0 脚手架（2026-11-28 完成）

### 做了什么

- **环境**：Ubuntu 22.04。uv 0.13.10 装在 `~/.local/bin`；Python 用 uv 管理的 3.12（`.python-version` 固定，系统自带的 3.10 没动）；ffmpeg 4.4.2 由使用者用 apt 安装，已确认有 libx264、aac、loudnorm、subtitles、drawtext。
- **工程**：uv 初始化，依赖为 fastapi、uvicorn、jinja2、sqlmodel、apscheduler、pydantic-settings、pyyaml、httpx，开发依赖 pytest。目录按 SPEC 第 4 节建好。
- **配置**（`app/config.py`）：读 `.env`、`config/settings.yaml`、`personas/mmu.yaml`、`config/qc_rules.yaml`。所有项必填，缺项、拼错、取值不对都会报出“哪个文件的哪一项”，多个问题一次报全。密钥用 SecretStr，不会出现在日志和报错里；适配层换成真实现时，对应的密钥才变成必填。
- **数据库**（`app/db/`）：SPEC 第 6 节的 11 张表，首次启动自动建库。SQLite 开了 WAL，操作台和 worker 两个进程可以同时读写。
- **后台任务**（`app/jobs.py`、`app/worker.py`）：`@register` 登记处理函数，worker 轮询 `jobs` 表按 `type` 分发；失败写 `error`，最多试 3 次；附 `echo` 示例任务。
- **操作台**（`app/web/`）：FastAPI + Jinja2 + HTMX。导航栏、“总览”页（任务队列各状态数量，每 2 秒自动刷新，带“投一个 echo 测试任务”按钮）、六个页面。htmx 存在本地，不依赖外网。
- **适配层**：`llm/`、`sources/`、`tiktok/`、`gen/`、`mail/` 各有接口（`base.py`）和不联网的假实现（`fake.py`），由 `adapters.*` 配置选择。
- **启动命令**：`uv run python -m app.web`、`uv run python -m app.worker`。
- **文档**：`CLAUDE.md`、`README.md`、本文件、`docs/platform-applications.md`（两个平台应用的申请要点和用途说明草稿）。

### 怎么验证的

- `uv run pytest`：45 个测试全过。覆盖配置加载与各种缺项报错、建库与 11 张表的字段、`echo` 任务从入队到完成、失败重试 3 次后标为失败、六个页面返回 200、五个假适配层。
- 真机：启动操作台和 worker，浏览器里六个页面都能打开；在总览页投了一个 echo 任务，worker 启动后它从“排队中”变成“已完成”。

### SPEC 没写、我自己定的

- **Python 3.12 而不是最新的 3.15**：M1 要装的 faster-whisper、PySceneDetect 依赖带编译产物的包，3.12 的现成安装包最全。
- **多了一个“总览”页**作首页，放任务队列数量。SPEC 说“首页显示任务队列各状态的数量”，又说收藏夹页首页显示 mmu 今天的收藏；我把任务数量放在单独的总览页，收藏夹保持为六个页面之一。M3 做收藏夹时可以再决定要不要把收藏夹设成首页。
- **设置页现在是只读的**，显示当前生效的配置和每个密钥填没填（不显示内容）。在线修改发布级别、上限、时段是 M4 的内容。
- **时间统一用带时区的 UTC**：这版 SQLModel 不接受不带时区的时间。
- **多加的字段**：`videos.hot`（“爆”标记）、`videos.cover_url`、`jobs.progress` 与 `jobs.result`（M1 要把进度写回 jobs）、`publish_jobs.account` 与 `error`、`creators` 的 `profile_url`、`tags`、`source_video_id`、`notes`（SPEC 5.5 的档案字段），以及各表的 `created_at`。
- **配置里多了 `llm.batch_model`、`worker.poll_seconds`、`worker.max_attempts`**。
- **worker 启动时会接管上次没跑完的任务**：异常退出留下的“进行中”任务，没到 3 次的放回队列，到了的标为失败。
- **操作台只监听 127.0.0.1**：没有登录，不暴露到局域网。

### 没做什么

- 六个页面除设置页外都是占位，业务模块（`scout/`、`storyboard/`、`remake/`、`publish/`、`creators/`）只有空包。
- 适配层只有假实现。`tiktok/` 的接口是按 SPEC 定的形状，M4、M5 对照官方文档实现时可能微调。
- APScheduler 已安装但还没用到，M3 接定时选片时启用。
- 没有数据库迁移工具，以后给已有的表加列需要写迁移步骤。

### 遗留问题

1. **发布线的审核风险（影响 M4 设计，需要使用者决定）**：官方文档显示 L1 推收件箱同样要过审，而且“只给自己账号上传内容的工具”被明确列为不可接受。详见 `docs/platform-applications.md`。
2. **Partner Center 应用的申请要求还没对照官方文档核对**，M4 开工时核对。
3. 跑测试时有一条弃用警告：starlette 的测试客户端建议把 httpx 换成 httpx2。不影响功能；SPEC 指定了 httpx，先不动。
4. git 提交身份只设在本仓库（`git config --local`），全局没有设。

### 下一步

M1 分镜拆解。需要使用者提供 Anthropic API 密钥（写进 `.env` 的 `ANTHROPIC_API_KEY`）；没拿到之前用假模型把流程做通。
