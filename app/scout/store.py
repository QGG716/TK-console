"""收藏的入库和读取：videos、video_metrics、scout_reviews 三张表，打分缓存，以及与 data/inbox/ 里文件的配对。

一条“收藏”就是一条带 scout_reviews 记录的视频。scout_reviews.breakdown 里除了五项分数还记了几样东西：

    {"scores": {"hook": 16, ...},   五项分数；待打分时是空的
     "source": "daily" | "manual",  每日选片收的，还是我手动收的
     "run_date": "2026-11-28",      哪一天（洛杉矶日期）的选片收的
     "label": "viral", "hot": false,  收藏时按数据分的类（我之后改分类不会动它）
     "pending": true}               手动收藏后还在等打分

scout_reviews.user_override 是我改成的分类：viral / commerce / rejected（不该收藏）。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from app.config import AppConfig, Persona
from app.db.models import (
    LABEL_COMMERCE,
    LABEL_VIRAL,
    Creator,
    ScoutReview,
    Storyboard,
    Video,
    VideoMetrics,
)
from app.sources import VideoCandidate
from app.sources.urls import parse_video_url
from app.storyboard import store as storyboard_store  # noqa: F401  收藏夹页判断“拆没拆过”时用
from app.storyboard.importer import ALLOWED_SUFFIXES, place_source
from app.storyboard.probe import VideoError, probe

from .classify import Classification
from .score import Correction, Scored

OVERRIDE_REJECTED = "rejected"
OVERRIDES = (LABEL_VIRAL, LABEL_COMMERCE, OVERRIDE_REJECTED)
SOURCE_DAILY = "daily"
SOURCE_MANUAL = "manual"

SCORE_CACHE = "scout_scores.json"
INBOX_SETTLE_SEC = 10  # 文件这么久没再变化，才当作已经拷完


# ── 入库 ──


def known_urls(session: Session) -> set[str]:
    return {url for url in session.exec(select(Video.url).where(Video.url.is_not(None))) if url}


def save_favorite(
    session: Session,
    candidate: VideoCandidate,
    classification: Classification,
    scored: Scored | None,
    *,
    source: str,
    run_date: date,
) -> Video:
    """收藏一条：写 videos、数据快照和打分。scored 为 None 表示先收下、打分稍后补。"""
    video = Video(
        url=candidate.url,
        author_handle=candidate.author_handle or None,
        caption=candidate.caption or None,
        duration=candidate.duration,
        posted_at=candidate.posted_at,
        label=classification.label,
        hot=classification.hot,
        cover_url=candidate.cover_url,
    )
    session.add(video)
    session.commit()
    session.refresh(video)
    add_metrics(session, video.id, candidate)
    session.add(
        ScoutReview(
            video_id=video.id,
            score=scored.total if scored else 0,
            breakdown={
                "scores": scored.scores if scored else {},
                "source": source,
                "run_date": run_date.isoformat(),
                "label": classification.label,
                "hot": classification.hot,
                "pending": scored is None,
            },
            reason=scored.reason if scored else "",
        )
    )
    session.commit()
    return video


def add_metrics(session: Session, video_id: int, candidate: VideoCandidate) -> None:
    session.add(
        VideoMetrics(
            video_id=video_id,
            plays=candidate.plays,
            likes=candidate.likes,
            comments=candidate.comments,
            shares=candidate.shares,
            linked_product=candidate.linked_product,
            units_sold=candidate.units_sold,
        )
    )
    session.commit()


def latest_review(session: Session, video_id: int) -> ScoutReview | None:
    return session.exec(
        select(ScoutReview).where(ScoutReview.video_id == video_id).order_by(ScoutReview.id.desc())
    ).first()


def latest_metrics(session: Session, video_id: int) -> VideoMetrics | None:
    return session.exec(
        select(VideoMetrics).where(VideoMetrics.video_id == video_id).order_by(VideoMetrics.id.desc())
    ).first()


def candidate_from_video(video: Video, metrics: VideoMetrics | None) -> VideoCandidate:
    """把库里的一条视频还原成打分用的候选数据。"""
    return VideoCandidate(
        url=video.url or f"local://{video.id}",
        author_handle=video.author_handle or "",
        caption=video.caption or "",
        duration=video.duration,
        posted_at=video.posted_at,
        cover_url=video.cover_url,
        plays=metrics.plays if metrics else None,
        likes=metrics.likes if metrics else None,
        comments=metrics.comments if metrics else None,
        shares=metrics.shares if metrics else None,
        linked_product=metrics.linked_product if metrics else None,
        units_sold=metrics.units_sold if metrics else None,
    )


# ── 我改过的分类 ──


def set_override(session: Session, video: Video, review: ScoutReview, choice: str) -> None:
    """记下我改成的分类。改成爆款 / 带货时视频的分类跟着变；改成“不该收藏”时视频的分类不动。"""
    if choice not in OVERRIDES:
        raise ValueError("分类只能是爆款、带货或不该收藏")
    original = (review.breakdown or {}).get("label")
    review.user_override = None if choice == original else choice  # 改回 mmu 原来的分类 = 撤销纠正
    session.add(review)
    if choice != OVERRIDE_REJECTED:
        video.label = choice
        if choice != LABEL_COMMERCE:
            video.hot = False
        session.add(video)
    session.commit()


def recent_corrections(session: Session, limit: int = 8) -> list[Correction]:
    """最近改过的几次分类，给打分当样例。"""
    rows = session.exec(
        select(ScoutReview, Video)
        .where(ScoutReview.video_id == Video.id, ScoutReview.user_override.is_not(None))
        .order_by(ScoutReview.id.desc())
        .limit(limit)
    ).all()
    return [
        Correction(
            caption=video.caption or "",
            author=video.author_handle or "",
            was=(review.breakdown or {}).get("label") or "",
            now=review.user_override,
            score=review.score,
        )
        for review, video in rows
    ]


# ── 收藏夹页用的读取 ──


@dataclass
class Favorite:
    video: Video
    review: ScoutReview
    metrics: VideoMetrics | None
    day: date  # 算在哪一天的选片里（洛杉矶日期）；补跑的算在该跑的那天
    storyboard_version: int | None
    in_creators: bool

    @property
    def info(self) -> dict:
        return self.review.breakdown or {}

    @property
    def scores(self) -> dict[str, int]:
        return self.info.get("scores") or {}

    @property
    def pending(self) -> bool:
        return bool(self.info.get("pending"))

    @property
    def manual(self) -> bool:
        return self.info.get("source") == SOURCE_MANUAL

    @property
    def rejected(self) -> bool:
        return self.review.user_override == OVERRIDE_REJECTED

    @property
    def engagement(self) -> float | None:
        m = self.metrics
        if m is None or not m.plays or all(v is None for v in (m.likes, m.comments, m.shares)):
            return None
        return ((m.likes or 0) + (m.comments or 0) + (m.shares or 0)) / m.plays


def local_date(moment: datetime, persona: Persona) -> date:
    return moment.astimezone(ZoneInfo(persona.timezone)).date()


def _day_of(review: ScoutReview, persona: Persona) -> date:
    recorded = (review.breakdown or {}).get("run_date")
    try:
        return date.fromisoformat(recorded)
    except (TypeError, ValueError):
        return local_date(review.created_at, persona)


def list_favorites(session: Session, persona: Persona, limit: int = 500) -> list[Favorite]:
    """全部收藏，新的在前。"""
    reviews: dict[int, ScoutReview] = {}
    for review in session.exec(select(ScoutReview).order_by(ScoutReview.id.desc()).limit(limit * 2)):
        reviews.setdefault(review.video_id, review)
    if not reviews:
        return []
    ids = list(reviews)
    videos = {v.id: v for v in session.exec(select(Video).where(Video.id.in_(ids)))}
    metrics: dict[int, VideoMetrics] = {}
    for row in session.exec(select(VideoMetrics).where(VideoMetrics.video_id.in_(ids)).order_by(VideoMetrics.id)):
        metrics[row.video_id] = row
    storyboards: dict[int, int] = {}
    for row in session.exec(select(Storyboard).where(Storyboard.video_id.in_(ids)).order_by(Storyboard.version)):
        storyboards[row.video_id] = row.version
    handles = {h for h in session.exec(select(Creator.handle))}

    favorites = [
        Favorite(
            video=videos[video_id],
            review=review,
            metrics=metrics.get(video_id),
            day=_day_of(review, persona),
            storyboard_version=storyboards.get(video_id),
            in_creators=bool(videos[video_id].author_handle) and videos[video_id].author_handle in handles,
        )
        for video_id, review in reviews.items()
        if video_id in videos
    ]
    favorites.sort(key=lambda f: (f.day, f.review.score, f.review.id), reverse=True)
    return favorites[:limit]


def count_daily(session: Session, run_date: date) -> int:
    """某一天（洛杉矶日期）的每日选片已经收了几条。"""
    wanted = run_date.isoformat()
    return sum(
        1
        for review in session.exec(select(ScoutReview))
        if (review.breakdown or {}).get("source") == SOURCE_DAILY and (review.breakdown or {}).get("run_date") == wanted
    )


# ── 打分缓存：没收藏的候选第二天还会出现在榜单上，不必每天重新问模型 ──


def load_score_cache(config: AppConfig) -> dict[str, dict]:
    path = config.data_dir / SCORE_CACHE
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_score_cache(config: AppConfig, cache: dict[str, dict], now: datetime, keep_days: int) -> None:
    """写回缓存，顺手清掉过期的（候选窗口之外的视频不会再出现在榜单上）。"""
    cutoff = (now - timedelta(days=keep_days)).isoformat()
    fresh = {url: entry for url, entry in cache.items() if entry.get("at", "") >= cutoff}
    (config.data_dir / SCORE_CACHE).write_text(json.dumps(fresh, ensure_ascii=False, indent=1), encoding="utf-8")


# ── 与 data/inbox/ 里的文件配对 ──


def inbox_files(config: AppConfig, settled_only: bool = False) -> list[Path]:
    """inbox 里的视频文件。settled_only 时跳过可能还在拷贝的（最近几秒还在变化的）。"""
    folder = config.data_dir / "inbox"
    if not folder.is_dir():
        return []
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ALLOWED_SUFFIXES)
    if settled_only:
        files = [p for p in files if time.time() - p.stat().st_mtime >= INBOX_SETTLE_SEC]
    return files


def waiting_for_file(session: Session) -> list[Video]:
    """收藏了但还没有本地文件的视频。"""
    ids = {review.video_id for review in session.exec(select(ScoutReview))}
    if not ids:
        return []
    query = select(Video).where(Video.id.in_(ids), Video.local_path.is_(None)).order_by(Video.id.desc())
    return list(session.exec(query).all())


def guess_match(file: Path, videos: list[Video]) -> Video | None:
    """按文件名猜它是哪条收藏：文件名里带着那条视频链接里的编号（下载工具通常这样命名）。"""
    digits = set(re.findall(r"\d{6,}", file.stem))
    matches = [v for v in videos if v.url and parse_video_url(v.url)[1] in digits]
    return matches[0] if len(matches) == 1 else None


def attach_file(session: Session, config: AppConfig, video: Video, file: Path) -> Video:
    """把 inbox 里的一个文件配给一条收藏：移进库里，补上时长。不是能处理的视频时抛 VideoError。"""
    if video.local_path:
        raise VideoError("这条收藏已经有本地文件了")
    suffix = file.suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise VideoError(f"只支持 {'、'.join(ALLOWED_SUFFIXES)} 文件")
    meta = probe(file)
    video.duration = round(meta.duration, 3)
    return place_source(session, config, video, file, suffix)


def pair_inbox(session: Session, config: AppConfig) -> list[tuple[str, int]]:
    """把 inbox 里能按文件名认出来的文件自动配对，返回 [(文件名, 视频 id)]。认不出来的留在原地。"""
    paired = []
    for file in inbox_files(config, settled_only=True):
        video = guess_match(file, waiting_for_file(session))
        if video is None:
            continue
        try:
            attach_file(session, config, video, file)
        except VideoError:
            continue
        paired.append((file.name, video.id))
    return paired
