# TikTok 宠物带货视频流水线

跑在自己电脑上的一套系统，把四件事串起来：mmu 选片 → 分镜拆解 → 翻拍与发布 → 达人建连。所有操作都在浏览器里的“操作台”完成。

完整规格见 [docs/SPEC.md](docs/SPEC.md)，进展见 [docs/PROGRESS.md](docs/PROGRESS.md)。

**当前进度：M0 脚手架已完成。** 操作台能打开、后台任务能跑，六个页面还是空的；四个业务模块从 M1 开始逐个实现。

## 安装

需要先装好两样东西：

```bash
sudo apt install -y ffmpeg
```

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

然后在工程目录里装依赖（uv 会自动准备 Python 3.12）：

```bash
uv sync
```

## 运行

开两个终端，各跑一条：

```bash
uv run python -m app.web
```

```bash
uv run python -m app.worker
```

第一条启动操作台，浏览器打开 <http://127.0.0.1:8000>。第二条启动后台任务进程，负责执行拆解、合成这类耗时的事。首次启动会自动建好 `data/` 目录和数据库。

验证是否正常：在操作台“总览”页点“投一个 echo 测试任务”，几秒内它应该从“排队中”变成“已完成”。

## 配置

| 文件 | 内容 |
| --- | --- |
| `config/settings.yaml` | 下载模式、模型、AI 镜头与缺口上限、发布级别与节奏、建连冷却、各适配层用真实现还是假实现 |
| `personas/mmu.yaml` | mmu 的人设：作息、阈值、打分口味 |
| `config/qc_rules.yaml` | 质检的规则清单 |
| `.env` | 密钥。把 `.env.example` 复制成 `.env` 再填 |

改完配置要重启两个进程。配置缺项或写错时，启动会直接报出是哪个文件的哪一项。

现在所有适配层都是 `fake`（不联网的假实现），所以不需要任何密钥就能运行和测试。

## 测试

```bash
uv run pytest
```

测试不联网、不需要任何账号。
