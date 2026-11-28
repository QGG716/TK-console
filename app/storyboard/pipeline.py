"""把拆解的各步串起来，并登记成 storyboard 后台任务。

任务参数：{"video_id": 视频在 videos 表里的 id}
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlmodel import Session

from app.config import AppConfig
from app.db.models import Video
from app.jobs import JobContext, register
from app.llm import LLMClient, get_llm

from . import store
from .describe import analyze_structure, build_storyboard, describe_shots
from .frames import extract_frames
from .probe import make_proxy, probe
from .schema import StoryboardDoc
from .shots import detect_shots
from .transcribe import Transcriber, WhisperTranscriber, speech_by_shot, transcribe_video

Progress = Callable[[float, str], None]


def run_storyboard(
    directory: Path,
    *,
    code: str,
    caption: str,
    config: AppConfig,
    llm: LLMClient,
    transcriber: Transcriber,
    progress: Progress = lambda fraction, stage: None,
) -> StoryboardDoc:
    """对 directory 里的原视频做完整拆解，写出 proxy.mp4、frames/、transcript.json，返回分镜（未保存）。"""
    settings = config.settings.storyboard

    progress(0.02, "读取视频信息")
    source = store.source_path(directory)
    probe(source)  # 文件有问题在这里就报出来

    progress(0.05, "转 30fps 代理文件")
    proxy = directory / "proxy.mp4"
    meta = make_proxy(source, proxy)

    progress(0.20, "切镜头")
    spans = detect_shots(proxy, meta.duration, threshold=settings.scene_threshold, min_sec=settings.min_shot_sec)

    progress(0.30, "抽关键帧")
    frames = extract_frames(proxy, spans, directory / "frames")

    progress(0.38, "转写口播")
    transcript = transcribe_video(proxy, meta, transcriber, directory / "transcript.json")
    speech = speech_by_shot(transcript.words, spans)

    progress(0.50, f"描述镜头 0/{len(spans)}")
    shots = describe_shots(
        llm,
        spans=spans,
        frames=frames,
        speech=speech,
        frames_dir=directory / "frames",
        duration=meta.duration,
        caption=caption,
        on_progress=lambda done, total: progress(0.50 + 0.40 * done / total, f"描述镜头 {done}/{total}"),
    )

    progress(0.92, "分析整体结构")
    structure = analyze_structure(llm, shots, meta.duration, caption)

    return build_storyboard(code, meta.duration, shots, structure)


@register("storyboard")
def storyboard_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    config = ctx.config
    with Session(ctx.engine) as session:
        video = session.get(Video, payload["video_id"])
        if video is None:
            raise ValueError(f"没有 id 为 {payload['video_id']} 的视频")
        directory = store.video_dir(config, video)
        code, caption = store.video_code(video.id), video.caption or ""

    settings = config.settings.storyboard
    doc = run_storyboard(
        directory,
        code=code,
        caption=caption,
        config=config,
        llm=get_llm(config),
        transcriber=WhisperTranscriber(settings.whisper_model, settings.whisper_device),
        progress=ctx.set_progress,
    )

    ctx.set_progress(0.98, "保存")
    with Session(ctx.engine) as session:
        video = session.get(Video, payload["video_id"])
        video.duration = doc.duration
        session.add(video)
        row = store.save_version(session, config, video, doc, edited_by_user=False)
        return {"storyboard_id": row.id, "version": row.version, "shot_count": doc.shot_count}
