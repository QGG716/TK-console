"""L0 手动发布：把成片、文案和发布说明写到 data/outbox/<日期>/<项目-版本>/，由使用者自己在 App 里发。"""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path

from app.config import AppConfig

from .slots import TZ, local_day


def caption_text(title: str, hashtags: list[str]) -> str:
    """发布时填的整段文案：标题，后面跟话题标签。"""
    tags = " ".join(f"#{tag}" for tag in hashtags)
    return f"{title} {tags}".strip()


def write_package(
    config: AppConfig,
    *,
    name: str,
    video: Path,
    title: str,
    hashtags: list[str],
    product_name: str,
    is_aigc: bool,
    account: str | None,
    scheduled_at: datetime,
) -> str:
    """写一份待手动发布的材料，返回相对 data/ 的目录。重复写会覆盖同名目录里的文件。"""
    relative = Path("outbox") / local_day(scheduled_at).isoformat() / name
    directory = config.data_dir / relative
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(video, directory / "video.mp4")
    (directory / "caption.txt").write_text(caption_text(title, hashtags) + "\n", encoding="utf-8")

    when = scheduled_at.astimezone(TZ).strftime("%Y-%m-%d %H:%M")
    steps = [
        "在 TikTok App 里上传 `video.mp4`。",
        "把 `caption.txt` 里的整段文字贴进文案。",
        "选一段音乐（成片里没有配乐）。",
        f"挂上商品：{product_name}。" if product_name else "挂上要卖的商品。",
    ]
    if is_aigc:
        steps.append("**打开“AI 生成内容”标注**：这条成片里有 AI 生成的镜头。")
    steps.append("发布后回操作台的“发布队列”，点这一条的“已手动发布”。")
    lines = [
        f"# 待发布：{name}",
        "",
        f"- 账号：{account or '（没有指定）'}",
        f"- 建议发布时间：{when}（洛杉矶时间）",
        f"- 标题：{title or '（没有标题）'}",
        f"- 话题标签：{' '.join('#' + tag for tag in hashtags) or '（没有）'}",
        f"- 要挂的商品：{product_name or '（没有填）'}",
        f"- AI 标注：{'要打开' if is_aigc else '不需要'}",
        "",
        "## 步骤",
        "",
        *[f"{i}. {step}" for i, step in enumerate(steps, start=1)],
        "",
    ]
    (directory / "发布说明.md").write_text("\n".join(lines), encoding="utf-8")
    return str(relative)
