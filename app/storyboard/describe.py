"""第五步：模型逐镜头填字段，再通读全部镜头给出整体结构，合成 storyboard.json 的内容。

口播（speech）直接用转写结果，不让模型重写；画面文字由模型从帧里读。
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.llm import LLMClient

from .schema import Shot, ShotDescription, StoryboardDoc, Structure, StructureAnalysis
from .shots import Span

CONCURRENCY = 4  # 同时描述几个镜头

SYSTEM = """你是短视频分镜师，帮一位把中国宠物用品卖到美国的卖家拆解 TikTok 上的宠物类短视频。
拆解是为了学习视频的结构（镜头节奏、钩子类型、段落划分），之后卖家会用自己的人、宠物和产品重新拍摄。

要求：
- 只描述看得到、听得到的内容，不要脑补画面外的情节。
- 描述和翻拍要点用简体中文，简短具体。
- 画面文字照原文抄写，不要翻译。
- role 取值的含义：hook 开头抓人；problem 交代痛点；demo 展示产品怎么用；proof 展示效果或证据；cta 号召行动。"""


def _shot_prompt(position: int, total: int, span: Span, duration: float, speech: str, caption: str) -> str:
    start, end = span
    lines = [
        f"这是一条 {duration:.1f} 秒视频的第 {position}/{total} 个镜头，时间 {start:.2f}–{end:.2f} 秒（{end - start:.2f} 秒）。",
        "上面三张图依次是这个镜头的首帧、中间帧、尾帧。",
        f"这个镜头里的口播或对白：{speech!r}" if speech else "这个镜头里没有识别到口播。",
    ]
    if caption:
        lines.append(f"整条视频的发布文案：{caption!r}")
    lines.append("请填写这个镜头的各个字段。")
    return "\n".join(lines)


def _structure_prompt(shots: list[Shot], duration: float, caption: str) -> str:
    lines = [f"下面是一条 {duration:.1f} 秒视频的全部 {len(shots)} 个镜头，按时间顺序："]
    for shot in shots:
        parts = [
            f"{shot.index}. {shot.start:.2f}–{shot.end:.2f}s",
            f"[{shot.role}]",
            shot.shot_size,
            shot.camera,
            shot.subject_action,
        ]
        if shot.on_screen_text:
            parts.append(f"画面文字：{shot.on_screen_text!r}")
        if shot.speech:
            parts.append(f"口播：{shot.speech!r}")
        if shot.product_visible:
            parts.append("产品出镜")
        lines.append(" · ".join(p for p in parts if p))
    if caption:
        lines.append(f"发布文案：{caption!r}")
    lines.append("请通读后给出钩子类型、段落划分、节奏和结构摘要。")
    return "\n".join(lines)


def describe_shots(
    llm: LLMClient,
    *,
    spans: list[Span],
    frames: list[list[str]],
    speech: list[str],
    frames_dir: Path,
    duration: float,
    caption: str = "",
    model: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[Shot]:
    total = len(spans)

    def describe(i: int) -> ShotDescription:
        return llm.complete_json(
            system=SYSTEM,
            prompt=_shot_prompt(i + 1, total, spans[i], duration, speech[i], caption),
            schema=ShotDescription,
            images=[frames_dir / name for name in frames[i]],
            model=model,
        )

    descriptions: list[ShotDescription] = []
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        for done, description in enumerate(pool.map(describe, range(total)), start=1):
            descriptions.append(description)
            if on_progress:
                on_progress(done, total)

    return [
        Shot(
            index=i + 1,
            start=round(start, 3),
            end=round(end, 3),
            duration=round(end - start, 3),
            speech=speech[i],
            frames=frames[i],
            **descriptions[i].model_dump(),
        )
        for i, (start, end) in enumerate(spans)
    ]


def analyze_structure(
    llm: LLMClient, shots: list[Shot], duration: float, caption: str = "", model: str | None = None
) -> Structure:
    analysis = llm.complete_json(
        system=SYSTEM,
        prompt=_structure_prompt(shots, duration, caption),
        schema=StructureAnalysis,
        model=model,
    )
    return Structure(**analysis.model_dump())


def build_storyboard(video_id: str, duration: float, shots: list[Shot], structure: Structure) -> StoryboardDoc:
    return StoryboardDoc(
        video_id=video_id,
        duration=round(duration, 3),
        shot_count=len(shots),
        structure=structure,
        shots=shots,
    )
