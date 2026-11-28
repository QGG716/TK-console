"""翻拍项目在磁盘上的存放。每次翻拍一个子目录：

data/projects/p_0001/
    assets/               我上传的实拍素材（原文件）
    proxies/<素材名>.mp4   30fps 代理文件，切镜头和抽帧用
    frames/<素材名>/       素材片段的关键帧
    vo/                   我上传的口播录音，用最新的一条
    gen/                  AI 生成的辅助镜头
    edit_plan.json        最新的一版规划
    copy.json             文案（口播稿、字幕、标题、话题标签）
    renders/render_vN.mp4          成片
    renders/render_vN.plan.json    出这一版成片时用的规划
    renders/render_vN.copy.json    出这一版成片时用的文案
    work/                 合成的中间文件，每次合成前清空
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlmodel import Session, select

from app.config import AppConfig
from app.db.models import AssetSegment, Project, Storyboard, Video
from app.storyboard import store as storyboard_store
from app.storyboard.schema import StoryboardDoc

from .schema import CopyDoc, EditPlan

ASSET_SUFFIXES = (".mp4", ".mov", ".m4v")
VOICE_SUFFIXES = (".wav", ".mp3", ".m4a", ".aac")

PLAN = "edit_plan.json"
COPY = "copy.json"

_UNSAFE = re.compile(r"[^\w.\-]+", re.UNICODE)


def project_code(project_id: int) -> str:
    return f"p_{project_id:04d}"


def project_dir(config: AppConfig, project_id: int) -> Path:
    return config.data_dir / "projects" / project_code(project_id)


def ensure_dirs(directory: Path) -> None:
    for sub in ("assets", "proxies", "frames", "vo", "gen", "renders"):
        (directory / sub).mkdir(parents=True, exist_ok=True)


def safe_name(filename: str) -> str:
    """把上传的文件名变成能安全落盘的名字：只留文字、数字、点、横线、下划线。"""
    name = Path(filename).name
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    stem = _UNSAFE.sub("_", stem).strip("._") or "file"
    return f"{stem[:80]}{suffix}"


def unique_path(directory: Path, name: str) -> Path:
    """同名文件已存在时在后面加序号。"""
    target = directory / name
    stem, suffix = target.stem, target.suffix
    n = 2
    while target.exists():
        target = directory / f"{stem}_{n}{suffix}"
        n += 1
    return target


# ── 参考分镜（只读 JSON，不碰参考视频文件）──


def storyboard_ref(storyboard: Storyboard) -> str:
    return f"{storyboard_store.video_code(storyboard.video_id)}@{storyboard.version}"


def load_storyboard(session: Session, config: AppConfig, project: Project) -> tuple[Storyboard, StoryboardDoc]:
    row = session.get(Storyboard, project.storyboard_id)
    if row is None:
        raise FileNotFoundError(f"项目 {project.id} 引用的分镜不存在")
    return row, storyboard_store.load_version(config, row)


def reference_frames_dir(session: Session, config: AppConfig, storyboard: Storyboard) -> Path:
    """参考视频的关键帧目录。只有质检的差异化检查和审片页会用到。"""
    video = session.get(Video, storyboard.video_id)
    return storyboard_store.video_dir(config, video) / "frames"


# ── 素材、录音 ──


def list_assets(directory: Path) -> list[Path]:
    folder = directory / "assets"
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ASSET_SUFFIXES)


def proxy_path(directory: Path, asset_name: str) -> Path:
    return directory / "proxies" / f"{asset_name}.mp4"


def asset_frames_dir(directory: Path, asset_name: str) -> Path:
    return directory / "frames" / asset_name


def list_segments(session: Session, project_id: int) -> list[AssetSegment]:
    query = select(AssetSegment).where(AssetSegment.project_id == project_id)
    return list(session.exec(query.order_by(AssetSegment.path, AssetSegment.start)).all())


def current_voiceover(directory: Path) -> str | None:
    """最新上传的一条录音，相对项目目录的路径；没有返回 None。"""
    folder = directory / "vo"
    if not folder.is_dir():
        return None
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VOICE_SUFFIXES]
    if not files:
        return None
    newest = max(files, key=lambda p: (p.stat().st_mtime, p.name))
    return f"vo/{newest.name}"


# ── 规划、文案 ──


def load_plan(directory: Path, name: str = PLAN) -> EditPlan | None:
    path = directory / name
    return EditPlan.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None


def save_plan(directory: Path, plan: EditPlan, name: str = PLAN) -> None:
    (directory / name).write_text(plan.dump_json(), encoding="utf-8")


def load_copy(directory: Path, name: str = COPY) -> CopyDoc | None:
    path = directory / name
    return CopyDoc.model_validate_json(path.read_text(encoding="utf-8")) if path.is_file() else None


def save_copy(directory: Path, doc: CopyDoc, name: str = COPY) -> None:
    (directory / name).write_text(doc.model_dump_json(indent=2), encoding="utf-8")


def render_name(version: int) -> str:
    return f"renders/render_v{version}.mp4"
