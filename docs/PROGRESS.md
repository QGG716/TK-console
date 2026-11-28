# 进展记录

每个里程碑一节：做了什么、没做什么、遗留问题。最新的在最上面。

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
