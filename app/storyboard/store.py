"""分镜在磁盘和数据库里的存放：每条参考视频一个子目录，分镜按版本保存。

data/library/<viral|commerce>/v_0001/
    source.mp4            原视频（上传的是 .mov 等就保留原后缀）
    proxy.mp4             30fps 代理文件
    frames/               按时间命名的关键帧，各版本共用
    transcript.json       词级转写
    storyboard.v1.json    模型拆出来的第一版
    storyboard.v2.json    之后每次保存一个新版本
    storyboard.json       最新版本的副本（下游模块读这个）
    storyboard.draft.json 合并、拆分后还没保存的草稿
"""

from __future__ import annotations

import shutil
from pathlib import Path

from sqlalchemy import func
from sqlmodel import Session, select

from app.config import AppConfig
from app.db.models import Storyboard, Video

from .frames import extract_frames
from .schema import StoryboardDoc
from .transcribe import Transcript

LATEST = "storyboard.json"
DRAFT = "storyboard.draft.json"


def video_code(video_id: int) -> str:
    return f"v_{video_id:04d}"


def video_dir(config: AppConfig, video: Video) -> Path:
    if not video.local_path:
        raise FileNotFoundError(f"视频 {video.id} 还没有本地文件")
    return config.data_dir / video.local_path


def source_path(directory: Path) -> Path:
    matches = sorted(directory.glob("source.*"))
    if not matches:
        raise FileNotFoundError(f"{directory.name} 里没有原视频")
    return matches[0]


def _write(path: Path, doc: StoryboardDoc) -> None:
    path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")


def _read(path: Path) -> StoryboardDoc:
    return StoryboardDoc.model_validate_json(path.read_text(encoding="utf-8"))


# ── 版本 ──


def list_versions(session: Session, video_id: int) -> list[Storyboard]:
    return list(
        session.exec(select(Storyboard).where(Storyboard.video_id == video_id).order_by(Storyboard.version)).all()
    )


def get_version(session: Session, video_id: int, version: int | None = None) -> Storyboard | None:
    """取指定版本；不指定就取最新的。"""
    query = select(Storyboard).where(Storyboard.video_id == video_id)
    if version is not None:
        query = query.where(Storyboard.version == version)
    return session.exec(query.order_by(Storyboard.version.desc())).first()


def load_version(config: AppConfig, storyboard: Storyboard) -> StoryboardDoc:
    return _read(config.data_dir / storyboard.json_path)


def save_version(
    session: Session, config: AppConfig, video: Video, doc: StoryboardDoc, *, edited_by_user: bool
) -> Storyboard:
    """存成新版本（版本号接着已有的往后排），并更新 storyboard.json。"""
    directory = video_dir(config, video)
    current = session.exec(select(func.max(Storyboard.version)).where(Storyboard.video_id == video.id)).one()
    version = (current or 0) + 1
    path = directory / f"storyboard.v{version}.json"
    _write(path, doc)
    shutil.copyfile(path, directory / LATEST)

    row = Storyboard(
        video_id=video.id,
        version=version,
        json_path=str(path.relative_to(config.data_dir)),
        edited_by_user=edited_by_user,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


# ── 草稿 ──


def load_draft(directory: Path) -> StoryboardDoc | None:
    path = directory / DRAFT
    return _read(path) if path.is_file() else None


def save_draft(directory: Path, doc: StoryboardDoc) -> None:
    _write(directory / DRAFT, doc)


def discard_draft(directory: Path) -> None:
    (directory / DRAFT).unlink(missing_ok=True)


# ── 辅助 ──


def load_transcript(directory: Path) -> Transcript:
    path = directory / "transcript.json"
    if not path.is_file():
        return Transcript()
    return Transcript.model_validate_json(path.read_text(encoding="utf-8"))


def fill_missing_frames(directory: Path, doc: StoryboardDoc) -> StoryboardDoc:
    """合并、拆分后的镜头没有关键帧，按新的起止时间从代理文件里补抽。"""
    missing = [shot for shot in doc.shots if not shot.frames]
    if not missing:
        return doc
    names = extract_frames(directory / "proxy.mp4", [(s.start, s.end) for s in missing], directory / "frames")
    by_index = {shot.index: frames for shot, frames in zip(missing, names)}
    shots = [s.model_copy(update={"frames": by_index[s.index]}) if s.index in by_index else s for s in doc.shots]
    return doc.model_copy(update={"shots": shots})
