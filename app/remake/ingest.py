"""素材入库：一个素材文件 → 代理文件 → 切镜头 → 抽帧 → 模型打标签 → 写 asset_segments。

复用分镜拆解的切镜头和抽帧。素材里一个连续镜头（take）太长时再均分成几个片段，
让标签能说清“哪几秒在拍什么”；规划时入出点可以跨片段，但不能跨出所在的连续镜头。

任务参数：{"project_id": 项目 id, "asset": assets/ 下的文件名}
"""

from __future__ import annotations

import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sqlmodel import Session, select

from app.config import AppConfig
from app.db.models import AssetSegment, Project
from app.jobs import JobContext, register
from app.llm import LLMClient, get_llm
from app.storyboard.frames import extract_frames
from app.storyboard.probe import make_proxy, probe
from app.storyboard.shots import Span, detect_shots

from . import store
from .schema import SegmentTags

MAX_SEGMENT_SEC = 6.0  # 一个片段最长多少秒，更长的连续镜头会被均分
CONCURRENCY = 4

SYSTEM = """你在帮一位把中国宠物用品卖到美国的卖家整理他自己拍的实拍素材，之后要用这些素材剪带货短视频。
每次给你一个素材片段的首、中、尾三帧，请如实描述，给片段打标签。

要求：
- 只写看得到的内容，不要脑补。
- 用简体中文，简短具体。
- “产品”指卖家要卖的那件商品；画面里出现了它才算产品出镜。"""


def split_take(span: Span, max_sec: float = MAX_SEGMENT_SEC) -> list[Span]:
    """把一个连续镜头均分成不超过 max_sec 的几段。"""
    start, end = span
    pieces = max(1, math.ceil((end - start) / max_sec - 1e-6))
    step = (end - start) / pieces
    return [(round(start + i * step, 3), round(start + (i + 1) * step, 3)) for i in range(pieces)]


def _prompt(asset: str, span: Span, product_name: str) -> str:
    start, end = span
    return "\n".join(
        [
            f"素材文件 {asset} 的第 {start:.2f}–{end:.2f} 秒（{end - start:.2f} 秒）。",
            "上面三张图依次是这个片段的首帧、中间帧、尾帧。",
            f"卖家要卖的产品：{product_name}",
            "请给这个片段打标签。",
        ]
    )


def ingest_asset(
    directory: Path,
    asset: str,
    *,
    product_name: str,
    config: AppConfig,
    llm: LLMClient,
    progress: Callable[[float, str], None] = lambda fraction, stage: None,
) -> list[dict[str, Any]]:
    """处理 assets/ 下的一个文件，返回每个片段的 {start, end, tags}（还没写库）。"""
    settings = config.settings.storyboard
    source = directory / "assets" / asset

    progress(0.05, "读取素材信息")
    source_meta = probe(source)

    progress(0.10, "转 30fps 代理文件")
    proxy = store.proxy_path(directory, asset)
    meta = make_proxy(source, proxy)

    progress(0.35, "切镜头")
    takes = detect_shots(proxy, meta.duration, threshold=settings.scene_threshold, min_sec=settings.min_shot_sec)
    pieces: list[tuple[Span, Span]] = [(piece, take) for take in takes for piece in split_take(take)]

    progress(0.45, "抽关键帧")
    frames_dir = store.asset_frames_dir(directory, asset)
    frames = extract_frames(proxy, [piece for piece, _take in pieces], frames_dir)

    def tag(i: int) -> SegmentTags:
        return llm.complete_json(
            system=SYSTEM,
            prompt=_prompt(asset, pieces[i][0], product_name),
            schema=SegmentTags,
            images=[frames_dir / name for name in frames[i]],
        )

    total = len(pieces)
    progress(0.50, f"打标签 0/{total}")
    tags: list[SegmentTags] = []
    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        for done, result in enumerate(pool.map(tag, range(total)), start=1):
            tags.append(result)
            progress(0.50 + 0.45 * done / total, f"打标签 {done}/{total}")

    return [
        {
            "start": piece[0],
            "end": piece[1],
            "tags": {
                **tags[i].model_dump(),
                "frames": frames[i],
                "take_start": take[0],
                "take_end": take[1],
                "has_audio": source_meta.has_audio,
                "width": source_meta.width,
                "height": source_meta.height,
            },
        }
        for i, (piece, take) in enumerate(pieces)
    ]


@register("asset_ingest")
def asset_ingest_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    config = ctx.config
    project_id, asset = payload["project_id"], payload["asset"]
    with Session(ctx.engine) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ValueError(f"没有 id 为 {project_id} 的翻拍项目")
        product_name = project.product_name

    directory = store.project_dir(config, project_id)
    rows = ingest_asset(
        directory, asset, product_name=product_name, config=config, llm=get_llm(config), progress=ctx.set_progress
    )

    path = f"assets/{asset}"
    with Session(ctx.engine) as session:
        # 同一个文件重新入库时，先清掉上一次的片段
        old = session.exec(
            select(AssetSegment).where(AssetSegment.project_id == project_id, AssetSegment.path == path)
        ).all()
        for row in old:
            session.delete(row)
        for row in rows:
            session.add(AssetSegment(project_id=project_id, path=path, **row))
        session.commit()
    return {"asset": asset, "segments": len(rows)}
