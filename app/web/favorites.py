"""收藏夹：mmu 今天收藏了什么、为什么；按日期和分类筛选；改分类；拆解；加入达人库；手动收藏；inbox 配对。"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session, select

from app import jobs
from app.db.models import (
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    LABEL_COMMERCE,
    LABEL_VIRAL,
    Creator,
    Job,
    ScoutReview,
    Video,
    utcnow,
)
from app.scout import schedule, store
from app.scout.classify import Classification, classify
from app.scout.score import LABEL_NAMES
from app.sources import VideoCandidate, get_source
from app.sources.urls import normalize_url, parse_video_url, profile_url
from app.storyboard.importer import ALLOWED_SUFFIXES, import_video
from app.storyboard.probe import VideoError

router = APIRouter()

ACTIVE = (JOB_QUEUED, JOB_RUNNING)
LABELS = {LABEL_COMMERCE: "带货", LABEL_VIRAL: "爆款"}


def _url(anchor: str = "", **params) -> str:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    return "/favorites" + (f"?{query}" if query else "") + (f"#{anchor}" if anchor else "")


def _back(request: Request, anchor: str = "", **params) -> RedirectResponse:
    """回到收藏夹，保留来时的筛选条件。"""
    keep = {k: request.query_params.get(k, "") for k in ("day", "label", "show")}
    return RedirectResponse(_url(anchor, **{**keep, **params}), status_code=303)


def _latest_run(session: Session) -> Job | None:
    return session.exec(select(Job).where(Job.type == schedule.JOB_TYPE).order_by(Job.id.desc())).first()


def _get_favorite(session: Session, video_id: int) -> tuple[Video, ScoutReview]:
    video = session.get(Video, video_id)
    review = store.latest_review(session, video_id) if video else None
    if video is None or review is None:
        raise HTTPException(404, "收藏里没有这条视频")
    return video, review


@router.get("/favorites", response_class=HTMLResponse)
def favorites_page(
    request: Request,
    day: str = "",
    label: str = "",
    show: str = "",
    error: str = "",
    notice: str = "",
    add_url: str = "",
):
    config = request.app.state.config
    persona = config.persona
    now = utcnow()
    # mmu 的“今天”从她上一次到点算起：22:30 之前看到的是昨晚那一轮，过了 22:30 才是今晚的
    today = schedule.due_date(now, persona)
    with Session(request.app.state.engine) as session:
        everything = store.list_favorites(session, persona)
        kept = [f for f in everything if not f.rejected]
        todays = [f for f in kept if f.day == today and not f.manual]

        shown = everything if show == "rejected" else kept
        if show == "rejected":
            shown = [f for f in shown if f.rejected]
        if day:
            shown = [f for f in shown if f.day.isoformat() == day]
        if label in LABELS:
            shown = [f for f in shown if f.video.label == label]

        run = _latest_run(session)
        waiting = store.waiting_for_file(session)
        inbox = [{"file": path, "guess": store.guess_match(path, waiting)} for path in store.inbox_files(config)]
        scoring = any(f.pending for f in everything)

        return request.app.state.templates.TemplateResponse(
            request,
            "favorites.html",
            {
                "active": "/favorites",
                "persona": persona,
                "today": today,
                "todays": todays,
                "room": max(0, persona.daily_favorites_max - len(todays)),
                "favorites": shown,
                "total": len(kept),
                "rejected_count": len(everything) - len(kept),
                "days": sorted({f.day for f in kept}, reverse=True),
                "day": day,
                "label": label,
                "show": show,
                "labels": LABELS,
                "label_names": LABEL_NAMES,
                "taste": persona.taste,
                "run": run if run and run.status in (*ACTIVE, JOB_FAILED) else None,
                "last_run": run if run and run.status == "done" else None,
                "running": bool(run and run.status in ACTIVE),
                "busy": bool(run and run.status in ACTIVE) or scoring,
                "next_run": schedule.next_run(now, persona),
                "inbox": inbox,
                "waiting": waiting,
                "accept": ",".join(ALLOWED_SUFFIXES),
                "source_impl": config.settings.adapters.sources,
                "llm_is_fake": config.settings.adapters.llm == "fake",
                "query": "&".join(f"{k}={quote(v)}" for k, v in (("day", day), ("label", label), ("show", show)) if v),
                "error": error,
                "notice": notice,
                "add_url": add_url,
            },
        )


@router.post("/favorites/run")
def favorites_run(request: Request):
    """现在跑一次选片。今天（洛杉矶日期）已经跑过或正在跑的话不重复排。"""
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        run = _latest_run(session)
        if run and run.status in ACTIVE:
            return _back(request, error="已经有一轮选片在跑了。")
        today = schedule.due_date(utcnow(), config.persona)
        # 手动触发不占每天定时的那一次，到点时照常再跑；同一天的几次合起来仍受每天收藏上限的限制
        jobs.enqueue(session, schedule.JOB_TYPE, {"date": today.isoformat(), "trigger": "manual"})
    return _back(request, notice="已经排上一轮选片。")


@router.post("/favorites/add")
def favorites_add(
    request: Request,
    url: str = Form(""),
    label: str = Form(""),
    caption: str = Form(""),
    file: UploadFile | None = None,
):
    """手动收藏一条：贴链接，或者传一个视频文件（也可以两样都给）。"""
    config = request.app.state.config
    url = normalize_url(url) if url.strip() else ""
    has_file = file is not None and bool(file.filename)
    if not url and not has_file:
        return _back(request, "add", error="贴一个视频链接，或者选一个视频文件。")
    if url and not url.startswith(("http://", "https://")):
        return _back(request, "add", error="链接要以 http:// 或 https:// 开头。")

    today = schedule.due_date(utcnow(), config.persona)
    with Session(request.app.state.engine) as session:
        if url and url in store.known_urls(session):
            return _back(request, "add", error="这条视频已经在收藏里了。")

        # 有链接时先问数据源要数据；要不到就只有链接
        candidate = get_source(config).get_video(url) if url else None
        known_to_source = candidate is not None
        if url and candidate is None:
            candidate = VideoCandidate(url=url, author_handle=parse_video_url(url)[0] or "")
        measured = classify(candidate, config.persona.thresholds) if candidate else Classification(None)
        chosen = label if label in LABELS else measured.label
        if chosen is None:
            has_data = candidate is not None and candidate.plays is not None
            why = "按数据它既够不上带货也够不上爆款" if has_data else "没有这条视频的数据，没法自动分类"
            # 把刚填的链接带回去，免得选完分类还要再贴一遍
            return _back(request, "add", error=f"{why}。要收的话，请在“分类”里选爆款或带货。", add_url=url)
        classification = Classification(chosen, hot=measured.hot and chosen == LABEL_COMMERCE, engagement=measured.engagement)

        if has_file:
            filename = Path(file.filename or "").name
            with tempfile.NamedTemporaryFile(dir=config.data_dir, prefix=".upload-", delete=False) as tmp:
                shutil.copyfileobj(file.file, tmp)
                tmp_path = Path(tmp.name)
            try:
                video, _job = import_video(
                    session, config, file=tmp_path, filename=filename, label=chosen,
                    caption=caption or (candidate.caption if candidate else ""),
                )  # fmt: skip
            except VideoError as exc:
                tmp_path.unlink(missing_ok=True)
                return _back(request, "add", error=str(exc))
            if candidate is not None:
                video.url = candidate.url
                video.author_handle = candidate.author_handle or None
                video.posted_at = candidate.posted_at
                video.cover_url = candidate.cover_url
                video.hot = classification.hot
                session.add(video)
                session.commit()
                store.add_metrics(session, video.id, candidate)
            session.add(
                ScoutReview(
                    video_id=video.id,
                    score=0,
                    breakdown={"scores": {}, "source": store.SOURCE_MANUAL, "run_date": today.isoformat(),
                               "label": chosen, "hot": classification.hot, "pending": True},
                )  # fmt: skip
            )
            session.commit()
        else:
            if caption.strip():
                candidate = candidate.model_copy(update={"caption": caption.strip()})
            video = store.save_favorite(
                session, candidate, classification, None, source=store.SOURCE_MANUAL, run_date=today
            )
        jobs.enqueue(session, "scout_score", {"video_id": video.id})
    note = "" if known_to_source or not url else "数据源里查不到这条链接，只记下了链接本身。"
    return _back(request, notice="已收藏，正在打分。" + note)


@router.post("/favorites/{video_id}/label")
def favorites_label(request: Request, video_id: int, label: str = Form(...)):
    with Session(request.app.state.engine) as session:
        video, review = _get_favorite(session, video_id)
        try:
            store.set_override(session, video, review, label)
        except ValueError as exc:
            return _back(request, error=str(exc))
    return _back(request, f"v{video_id}")


@router.post("/favorites/{video_id}/storyboard")
def favorites_storyboard(request: Request, video_id: int):
    """拆解：有本地文件才行；还没拆过就排一个拆解任务，然后去分镜页。"""
    with Session(request.app.state.engine) as session:
        video, _review = _get_favorite(session, video_id)
        if not video.local_path:
            return _back(request, f"v{video_id}", error="这条还没有本地文件。先把视频文件放进 data/inbox/ 并配对。")
        has_storyboard = store.storyboard_store.get_version(session, video_id) is not None
        active = any(
            (job.payload or {}).get("video_id") == video_id
            for job in session.exec(select(Job).where(Job.type == "storyboard", Job.status.in_(ACTIVE)))
        )
        if not has_storyboard and not active:
            jobs.enqueue(session, "storyboard", {"video_id": video_id})
    return RedirectResponse(f"/storyboards/{video_id}", status_code=303)


@router.post("/favorites/{video_id}/creator")
def favorites_creator(request: Request, video_id: int):
    """加入达人库：给这条视频的作者建一份档案，能从数据源查到的资料先填上。"""
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        video, _review = _get_favorite(session, video_id)
        handle = (video.author_handle or "").lstrip("@")
        if not handle:
            return _back(request, f"v{video_id}", error="这条视频没有作者信息，没法建档。")
        if session.exec(select(Creator).where(Creator.handle == handle)).first() is None:
            info = get_source(config).get_creator(handle)
            session.add(
                Creator(
                    handle=handle,
                    profile_url=(info.profile_url if info else None) or (profile_url(video.url, handle) if video.url else None),
                    followers=info.followers if info else None,
                    avg_plays=info.avg_plays_30d if info else None,
                    tags=list(info.tags) if info else [],
                    is_affiliate=info.is_affiliate if info else None,
                    email=info.email if info else None,
                    source_video_id=video.id,
                )
            )
            session.commit()
    return _back(request, f"v{video_id}", notice=f"@{handle} 已加入达人库。")


@router.post("/favorites/inbox/pair")
def favorites_pair(request: Request, file: str = Form(...), video_id: int = Form(...)):
    config = request.app.state.config
    path = config.data_dir / "inbox" / Path(file).name
    with Session(request.app.state.engine) as session:
        video, _review = _get_favorite(session, video_id)
        if not path.is_file():
            return _back(request, "inbox", error=f"inbox 里没有 {Path(file).name}。")
        try:
            store.attach_file(session, config, video, path)
        except VideoError as exc:
            return _back(request, "inbox", error=str(exc))
    return _back(request, f"v{video_id}", notice=f"{Path(file).name} 已配给这条收藏，可以拆解了。")


@router.post("/favorites/inbox/auto")
def favorites_pair_auto(request: Request):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        paired = store.pair_inbox(session, config)
    return _back(request, "inbox", notice=f"按文件名配上了 {len(paired)} 个文件。")
