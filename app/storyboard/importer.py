"""手动导入：把一个本地视频文件收进库里，并排一个拆解任务。"""

from __future__ import annotations

import shutil
from pathlib import Path

from sqlmodel import Session

from app import jobs
from app.config import AppConfig
from app.db.models import LABEL_COMMERCE, LABEL_VIRAL, Job, Video

from .probe import VideoError, probe
from .store import video_code

ALLOWED_SUFFIXES = (".mp4", ".mov", ".m4v")
LABELS = {LABEL_VIRAL: "爆款", LABEL_COMMERCE: "带货"}


def import_video(
    session: Session,
    config: AppConfig,
    *,
    file: Path,
    filename: str,
    label: str,
    caption: str = "",
) -> tuple[Video, Job]:
    """file 是已经落盘的临时文件，导入成功后会被移进库里。不是能处理的视频时抛 VideoError。"""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise VideoError(f"只支持 {'、'.join(ALLOWED_SUFFIXES)} 文件，收到的是 {filename!r}")
    if label not in LABELS:
        raise VideoError("分类要选“爆款”或“带货”")
    meta = probe(file)

    video = Video(caption=caption.strip() or Path(filename).stem, duration=round(meta.duration, 3), label=label)
    session.add(video)
    session.commit()
    session.refresh(video)

    place_source(session, config, video, file, suffix)
    job = jobs.enqueue(session, "storyboard", {"video_id": video.id})
    return video, job


def place_source(session: Session, config: AppConfig, video: Video, file: Path, suffix: str) -> Video:
    """把视频文件移进这条视频在库里的目录（library/<分类>/v_编号/source.后缀），并记下目录。"""
    relative = Path("library") / (video.label or LABEL_VIRAL) / video_code(video.id)
    directory = config.data_dir / relative
    directory.mkdir(parents=True, exist_ok=True)
    shutil.move(str(file), directory / f"source{suffix}")

    video.local_path = str(relative)
    session.add(video)
    session.commit()
    session.refresh(video)
    return video
