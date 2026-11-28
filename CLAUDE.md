# TikTok 宠物带货视频流水线

单人使用的本地系统：选片（mmu）→ 分镜拆解 → 翻拍与发布 → 达人建连。所有操作在浏览器里的“操作台”完成。

**每次新会话先读：本文件 → `docs/SPEC.md`（完整规格）→ `docs/PROGRESS.md`（做到哪了、遗留问题）。**
按 SPEC 第 9 节的里程碑 M0→M5 顺序做，一次一个；做完一个就更新 README 和 PROGRESS、提交、停下来汇报，等使用者说继续。

## 不能越过的线（SPEC 第 2 节摘要）

这些来自平台规则，优先于“全自动”：

- 不写任何驱动浏览器或模拟 App 去刷 TikTok、点赞、收藏、关注、发私信的代码；不做代理轮换、指纹伪装、验证码处理。mmu 是选片程序，不是 TikTok 账号。
- 往 TikTok 写东西（发布、邀约、站内消息）只走官方接口（`app/tiktok/`）。
- 翻拍只学参考视频的结构。规划和合成只读分镜 JSON，不读参考视频文件；只有质检的差异化检查可以读参考视频关键帧。
- 成片只剪使用者上传的实拍素材。AI 生成只用于不出现产品的镜头，默认不超过成片时长的 20%，用了就在发布时打 AI 标注。
- 任何对外发送（发布、邀约、邮件）必须先在操作台得到使用者确认，不做无人值守的群发。
- 参考视频自动下载是独立适配器，默认关闭，只有 `download.mode: auto` 时才加载。
- 密钥只从 `.env` 读取，不写进代码、日志或提交记录。

## 常用命令

```bash
uv sync                          # 装依赖（Python 3.12，由 .python-version 固定）
uv run python -m app.web         # 操作台 http://127.0.0.1:8000 （--reload 开发用，--port 换端口）
uv run python -m app.worker      # 后台任务进程
uv run pytest                    # 全部测试（约 3 到 4 分钟），不联网、不需要任何账号
uv run pytest --ignore=tests/test_remake.py --ignore=tests/test_web_remake.py   # 跳过要真合成视频的慢测试
uv run pytest tests/test_worker.py -k retried   # 跑单个测试
```

系统依赖：ffmpeg / ffprobe（`sudo apt install ffmpeg`）。

## 目录

| 路径 | 内容 |
| --- | --- |
| `app/config.py` | 读 `.env`、`config/settings.yaml`、`personas/mmu.yaml`、`config/qc_rules.yaml`，启动时校验 |
| `app/db/` | 11 张表（`models.py`）、建库、连接、给已有的表补新列（`__init__.py`） |
| `app/jobs.py` | 任务入队、处理函数登记（`@register`）、`echo` 示例任务 |
| `app/worker.py` | 轮询 `jobs` 表并执行 |
| `app/web/` | 操作台：`main.py` 路由，`templates/`，`static/`（htmx 存在本地） |
| `app/{llm,sources,tiktok,gen,mail}/` | 适配层：`base.py` 接口，`fake.py` 不联网的假实现，`__init__.py` 里的 `get_*()` 按配置选实现 |
| `app/storyboard/` | 分镜拆解（已实现）：`probe` → `shots` → `frames` → `transcribe` → `describe`，由 `pipeline.py` 串成 `storyboard` 任务；`store.py` 管文件与版本，`edit.py` 合并拆分，`export.py` 导出 |
| `app/web/storyboards.py` | 分镜页的路由 |
| `app/remake/` | 翻拍（已实现）：`ingest` 素材入库 → `plan` 规划 → `gaps` 把关与 AI 镜头 → `copy` 文案 → `render` 合成 → `qc` 质检，由 `pipeline.py` 串成 `remake` 任务；`schema.py` 是 `edit_plan.json` 等结构，`store.py` 管项目目录 |
| `app/web/remake.py` | 翻拍工作台的路由（建项目、素材与录音、出片、审片） |
| `app/scout/` | mmu 选片（已实现）：`filter` 粗筛 → `classify` 分类 → `score` 打分，由 `pipeline.py` 串成 `scout_run` 任务（另有单条打分的 `scout_score`）；`store.py` 管入库、纠正记录、打分缓存、inbox 配对；`schedule.py` 是每天的定时和补跑 |
| `app/web/favorites.py` | 收藏夹页的路由 |
| `app/sources/` | 候选视频数据：`fake`、`manual`（读 inbox 里的 CSV）；`download.py` / `auto_download.py` 是参考视频的自动下载，默认不加载 |
| `app/publish/` | 发布（已实现）：`service.py` 是发布队列的全部规则（排期、确认、推送、轮询、重试），`slots.py` 算发布时刻，`outbox.py` 写 L0 的材料，`settings.py` 读写发布设置，`jobs.py` 是两个后台任务和定时 |
| `app/tiktok/` | TikTok 官方接口：`official.py`（Content Posting API）、`oauth.py`（授权）、`tokens.py`（令牌存取）、`fake.py` |
| `app/web/publish.py` | 发布队列页、L2 发布确认页、设置页里的发布设置与账号授权 |
| `app/creators/` | 达人库与建连，M5 实现 |
| `config/`、`personas/` | 使用者会自己改的配置 |
| `data/` | 运行数据，不进版本库，启动时自动建子目录 |
| `tests/` | pytest；测试视频用 ffmpeg 现场合成 |

## 工程约定

- **界面和注释用中文**；面向美国观众的内容（口播、字幕、标题、邀约）用英文。汇报用中文、简短。
- **外部依赖都走适配层**。新增外部调用时先在 `base.py` 加接口方法，再同时写真实现和假实现；测试只用假实现。
- **时间一律用带时区的 UTC**（`app.db.models.utcnow()`）。库里存 UTC；按洛杉矶时间的计算和显示在用到时用 `zoneinfo` 换算。不带时区的时间写库会报错。
- **配置项都是必填**，不在代码里藏默认值；加配置项时同时改 `config/settings.yaml`、`app/config.py` 的模型和 `tests/test_config.py`。加密钥时同时改 `.env.example` 和 `Secrets`（有测试核对两边一致）。
- **后台任务**：处理函数签名 `handler(payload, ctx) -> dict | None`，用 `ctx.set_progress()` 写进度；抛异常即失败，worker 最多试 3 次。耗时的事（拆解、合成、调接口）都做成任务，不在网页请求里直接跑。
- **新的后台任务**：在模块里用 `@register` 登记，并在 `app/worker.py` 顶部导入那个模块（否则 worker 不认识这个类型）。
- **分镜文件**：每条参考视频一个目录，布局见 `app/storyboard/store.py` 开头的说明。分镜按版本保存（`storyboard.vN.json`），`storyboard.json` 永远是最新版的副本，下游模块读它。关键帧按时间命名，各版本共用。
- **调模型**：一律走 `LLMClient.complete_json()`，传 pydantic 结构；字段的 `description` 会随 JSON 结构发给模型，写清楚。不要在别处直接用 anthropic SDK。
- **测试视频**：用 `tests/fixtures/make_video.py` 现场合成。注意相邻两段画面要差别明显（见文件里的说明）。
- **表结构改动**：没有迁移工具。`init_db` 建不存在的表，并给已有的表补上模型里新加的列（`add_missing_columns`）；所以新加的列必须可空。改名、改类型、删列不支持，真要做时写迁移步骤并记进 PROGRESS。
- **翻拍的红线落在代码里的位置**：规划（`plan.py`）和合成（`render.py`）只接收分镜 JSON 和项目目录，不要给它们传参考视频的路径；读参考关键帧的只有 `qc.frame_similarity_check`。产品出镜的缺口只能补拍、AI 占比上限由 `plan.validate_plan` 和 `gaps.check_gates` 把关，改规划逻辑时这两处的测试必须保持通过。
- **翻拍项目的文件**：布局见 `app/remake/store.py` 开头的说明。`edit_plan.json` 的字段名按 SPEC 第 7 节（`in`、`out`），代码里对应 `in_point`、`out_point`，写文件用 `EditPlan.dump_json()`。
- **ffmpeg 滤镜里的文件名**：用 `run_ffmpeg(..., cwd=目录)` 加相对文件名，不要把带中文或特殊字符的绝对路径写进滤镜参数。
- **选片的时间**：“哪一天的选片”一律指洛杉矶日期，用 `schedule.due_date()` 算，不要用本机日期或 UTC 日期。一条收藏算在哪天看 `scout_reviews.breakdown["run_date"]`。
- **scout_reviews.breakdown 的结构**见 `app/scout/store.py` 开头：五项分数在 `scores` 里，另外记了来源、哪一轮、收藏时的分类。
- **数据源没给的字段保持 None**，粗筛和分类都把 None 当“不知道”，不当作 0，也不猜。接供应商时照 `docs/data-vendors.md` 核对字段，缺的列出来告诉使用者。
- **假模型的演示回答**：某个结构在占位值下走不出结果时（比如打分全 0），在业务模块里往 `app.llm.fake.DEFAULT_RESPONDERS` 登记一个，文字里标明“（假）”。
- **没确认的不发**：往 TikTok 发东西的唯一入口是 `publish.service.push`，它只处理 `confirmed_at` 有值的任务。新加任何对外发送的路径，都要先有使用者在页面上的逐条确认，并写测试证明没确认时什么都没发。
- **发布设置每次用到都重新读**：用 `publish.settings.current(config)`，不要用启动时的 `config.settings.publish`（设置页会改它，而操作台和 worker 是两个进程）。
- **publish_jobs.details 是 JSON 列**：改它要整个换成新字典（`service._update`），原地改数据库不会存。结构见 `app/publish/service.py` 开头。
- **发布的时间**：排期、每日上限都按洛杉矶日期算（`publish.slots`）。
- **令牌**：TikTok 授权后的令牌存在 `data/tiktok_tokens.json`，不进日志、不显示在页面上；刷新令牌每次刷新都会换，刷新后必须立刻存。
- **平台接口的写法以官方文档为准**，核对日期和要点记在 `docs/platform-applications.md`。改 `app/tiktok/official.py` 前先重新看一眼文档有没有变。
- **静态文件**：模板里引用时带 `?v={{ static_version }}`，否则改了样式浏览器还会用缓存里的旧版本。
- **操作台只监听 127.0.0.1**，没有登录。
- 换技术栈、偏离 SPEC、或官方文档与 SPEC 不一致且影响设计时，先停下来问使用者。
- 平台接口以当期官方文档为准，SPEC 里的平台信息是 2026-11-28 核对的，不少来自第三方转述。核对结果记在 `docs/PROGRESS.md` 和 `docs/platform-applications.md`。
