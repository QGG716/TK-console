"""每日选片（scout_run 任务）和单条打分（scout_score 任务）。

scout_run：取销量榜和播放榜 → 粗筛 → 分类 → 打分 → 达到 min_score 的按分数取前几名收藏 → 配对 inbox 里的文件。
    任务参数：{"date": "2026-11-28"（洛杉矶日期）, "trigger": "schedule" | "catch_up" | "manual"}
scout_score：给一条已经收下的视频打分（手动收藏时用）。有本地文件并拆解过的，会带上关键帧和口播。
    任务参数：{"video_id": 视频 id}
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session

from app.config import AppConfig
from app.db.models import Video, utcnow
from app.jobs import JobContext, register
from app.llm import LLMClient, get_llm
from app.sources import VideoCandidate, VideoSource, get_source
from app.storyboard import store as storyboard_store

from . import store
from .classify import Classification, classify
from .filter import coarse_filter
from .score import Scored, score_video

REGION = "US"  # mmu 只看美国区
LIST_LIMIT = 100  # 每个榜单取多少条
CONCURRENCY = 4
MAX_KEYFRAMES = 6  # 打分时最多带几张关键帧


def run_scout(
    engine: Engine,
    config: AppConfig,
    *,
    run_date: date,
    source: VideoSource,
    llm: LLMClient,
    now: datetime | None = None,
    progress: Callable[[float, str], None] = lambda fraction, stage: None,
) -> dict[str, Any]:
    """跑一轮选片，返回各步的条数。"""
    persona = config.persona
    now = now or utcnow()

    progress(0.05, "取销量榜和播放榜")
    candidates: list[VideoCandidate] = []
    for ranking in ("sales", "plays"):
        candidates += source.list_candidates(
            region=REGION, category=persona.niche, days=persona.candidate.days, ranking=ranking, limit=LIST_LIMIT
        )

    with Session(engine) as session:
        known = store.known_urls(session)
        corrections = store.recent_corrections(session)
        room = max(0, persona.daily_favorites_max - store.count_daily(session, run_date))

    progress(0.15, "粗筛与分类")
    filtered = coarse_filter(candidates, persona, known, now)
    classified = [(c, classify(c, persona.thresholds)) for c in filtered.kept]
    classified = [(c, k) for c, k in classified if k.label is not None]

    # 打分：昨天打过分但没收藏的，直接用缓存里的分数
    cache = store.load_score_cache(config)
    todo = [(c, k) for c, k in classified if c.url not in cache]
    total = len(todo)
    progress(0.25, f"打分 0/{total}")

    def score(pair: tuple[VideoCandidate, Classification]) -> Scored:
        candidate, classification = pair
        return score_video(
            llm, persona, candidate, classification, corrections=corrections, model=config.settings.llm.batch_model
        )

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        for done, ((candidate, _k), scored) in enumerate(zip(todo, pool.map(score, todo)), start=1):
            cache[candidate.url] = {"scores": scored.scores, "reason": scored.reason, "at": now.isoformat()}
            progress(0.25 + 0.6 * done / max(total, 1), f"打分 {done}/{total}")

    ranked = []
    for candidate, classification in classified:
        entry = cache[candidate.url]
        ranked.append((candidate, classification, Scored(scores=entry["scores"], reason=entry["reason"])))
    passed = [item for item in ranked if item[2].total >= persona.min_score]
    passed.sort(key=lambda item: item[2].total, reverse=True)
    chosen = passed[:room]

    progress(0.90, "收藏")
    with Session(engine) as session:
        for candidate, classification, scored in chosen:
            store.save_favorite(
                session, candidate, classification, scored, source=store.SOURCE_DAILY, run_date=run_date
            )
            cache.pop(candidate.url, None)  # 收藏了的以后由“已经收藏过”挡住，不用留在缓存里
        paired = store.pair_inbox(session, config)
    store.save_score_cache(config, cache, now, keep_days=persona.candidate.days + 2)

    return {
        "run_date": run_date.isoformat(),
        "candidates": len(candidates),
        "dropped": filtered.dropped,
        "after_filter": len(filtered.kept),
        "classified": len(classified),
        "scored": total,
        "from_cache": len(classified) - total,
        "passed": len(passed),
        "favorited": len(chosen),
        "paired": len(paired),
    }


@register("scout_run")
def scout_run_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    config = ctx.config
    run_date = date.fromisoformat(payload["date"])
    return run_scout(
        ctx.engine,
        config,
        run_date=run_date,
        source=get_source(config),
        llm=get_llm(config),
        progress=ctx.set_progress,
    )


def _local_material(config: AppConfig, session: Session, video: Video) -> tuple[list[Path], str]:
    """这条视频拆解过的话，取几张关键帧和口播，打分时一起交给模型。"""
    if not video.local_path:
        return [], ""
    row = storyboard_store.get_version(session, video.id)
    if row is None:
        return [], ""
    doc = storyboard_store.load_version(config, row)
    frames_dir = storyboard_store.video_dir(config, video) / "frames"
    step = max(1, -(-len(doc.shots) // MAX_KEYFRAMES))  # 镜头多时隔几个取一张
    frames = [frames_dir / shot.frames[0] for shot in doc.shots[::step] if shot.frames]
    transcript = " ".join(shot.speech for shot in doc.shots if shot.speech)
    return [path for path in frames if path.is_file()][:MAX_KEYFRAMES], transcript


@register("scout_score")
def scout_score_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    config = ctx.config
    persona = config.persona
    with Session(ctx.engine) as session:
        video = session.get(Video, payload["video_id"])
        if video is None:
            raise ValueError(f"没有 id 为 {payload['video_id']} 的视频")
        review = store.latest_review(session, video.id)
        if review is None:
            raise ValueError(f"视频 {video.id} 不在收藏里")
        candidate = store.candidate_from_video(video, store.latest_metrics(session, video.id))
        measured = classify(candidate, persona.thresholds)
        classification = Classification(label=video.label, hot=video.hot, engagement=measured.engagement)
        corrections = store.recent_corrections(session)
        images, transcript = _local_material(config, session, video)

    ctx.set_progress(0.3, "打分")
    scored = score_video(
        get_llm(config),
        persona,
        candidate,
        classification,
        corrections=corrections,
        images=images,
        transcript=transcript,
        model=config.settings.llm.batch_model,
    )

    with Session(ctx.engine) as session:
        review = store.latest_review(session, payload["video_id"])
        review.score = scored.total
        review.reason = scored.reason
        review.breakdown = {**(review.breakdown or {}), "scores": scored.scores, "pending": False}
        session.add(review)
        session.commit()
    return {"video_id": payload["video_id"], "score": scored.total, "keyframes": len(images)}
