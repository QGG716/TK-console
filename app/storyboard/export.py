"""把分镜导出成 Markdown，发给拍摄的人当脚本。"""

from __future__ import annotations

from .schema import StoryboardDoc


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip() or "—"


def to_markdown(doc: StoryboardDoc, title: str = "") -> str:
    structure = doc.structure
    lines = [
        f"# 分镜脚本：{title or doc.video_id}",
        "",
        f"- 镜头数：{doc.shot_count}",
        f"- 总时长：{doc.duration:.1f} 秒",
        f"- 平均镜头时长：{doc.average_shot_duration:.1f} 秒",
    ]
    if structure.hook_type:
        lines.append(f"- 钩子类型：{structure.hook_type}")
    if structure.segments:
        lines.append(f"- 段落：{' → '.join(structure.segments)}")
    if structure.pacing:
        lines.append(f"- 节奏：{structure.pacing}")
    if structure.summary:
        lines += ["", structure.summary]

    lines += [
        "",
        "| 镜头 | 时间 | 时长 | 景别 | 运镜 | 画面 | 画面文字 | 口播 | 声音 | 作用 | 产品出镜 | 翻拍要点 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for shot in doc.shots:
        lines.append(
            "| "
            + " | ".join(
                [
                    str(shot.index),
                    f"{shot.start:.1f}–{shot.end:.1f}s",
                    f"{shot.duration:.1f}s",
                    _cell(shot.shot_size),
                    _cell(shot.camera),
                    _cell(shot.subject_action),
                    _cell(shot.on_screen_text),
                    _cell(shot.speech),
                    _cell(shot.audio),
                    shot.role,
                    "是" if shot.product_visible else "否",
                    _cell(shot.remake_note),
                ]
            )
            + " |"
        )
    return "\n".join(lines) + "\n"
