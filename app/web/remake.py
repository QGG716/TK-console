"""翻拍工作台：建项目、传素材和录音、出片、并排审片、通过或打回。"""

from __future__ import annotations

import shutil
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlmodel import Session, select

from app import jobs
from app.db.models import (
    JOB_FAILED,
    JOB_QUEUED,
    JOB_RUNNING,
    PROJECT_APPROVED,
    PROJECT_DRAFT,
    PROJECT_NEEDS_RESHOOT,
    PROJECT_REJECTED,
    PROJECT_REVIEW,
    PUBLISH_PENDING,
    AssetSegment,
    Job,
    Project,
    PublishJob,
    Render,
    Storyboard,
    Video,
)
from app.publish import service as publish_service
from app.remake import store
from app.remake.copy import copy_overlap, reference_text
from app.remake.gaps import check_gates, reshoot_markdown
from app.remake.qc import QCReport
from app.remake.render import audio_duration
from app.remake.schema import CopyDoc, CopyLine
from app.storyboard import store as storyboard_store
from app.storyboard.probe import VideoError, probe

router = APIRouter()

STATUS_LABELS = {
    PROJECT_DRAFT: "待出片",
    PROJECT_NEEDS_RESHOOT: "先补拍",
    PROJECT_REVIEW: "待审",
    PROJECT_APPROVED: "已通过",
    PROJECT_REJECTED: "已打回",
}
ACTIVE = (JOB_QUEUED, JOB_RUNNING)


def _url(project_id: int, anchor: str = "", **params) -> str:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    return f"/remake/{project_id}" + (f"?{query}" if query else "") + (f"#{anchor}" if anchor else "")


def _get_project(session: Session, project_id: int) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise HTTPException(404, "没有这个翻拍项目")
    return project


def _project_jobs(session: Session, project_id: int) -> tuple[Job | None, dict[str, Job]]:
    """这个项目最近的一个出片任务，以及每个素材最近的一个入库任务。"""
    remake: Job | None = None
    ingest: dict[str, Job] = {}
    query = select(Job).where(Job.type.in_(("remake", "asset_ingest"))).order_by(Job.id.desc()).limit(1000)
    for job in session.exec(query):
        payload = job.payload or {}
        if payload.get("project_id") != project_id:
            continue
        if job.type == "remake":
            remake = remake or job
        else:
            ingest.setdefault(payload.get("asset", ""), job)
    return remake, ingest


# ── 列表与建项目 ──


@router.get("/remake", response_class=HTMLResponse)
def remake_list(request: Request):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        rows = []
        for project in session.exec(select(Project).order_by(Project.id.desc())):
            storyboard = session.get(Storyboard, project.storyboard_id)
            video = session.get(Video, storyboard.video_id) if storyboard else None
            renders = session.exec(
                select(Render).where(Render.project_id == project.id).order_by(Render.version.desc())
            ).all()
            remake, ingest = _project_jobs(session, project.id)
            rows.append(
                {
                    "project": project,
                    "code": store.project_code(project.id),
                    "reference": (video.caption if video else "") or (store.storyboard_ref(storyboard) if storyboard else ""),
                    "storyboard": storyboard,
                    "assets": len(store.list_assets(store.project_dir(config, project.id))),
                    "renders": len(renders),
                    "busy": bool(remake and remake.status in ACTIVE) or any(j.status in ACTIVE for j in ingest.values()),
                }
            )
        return request.app.state.templates.TemplateResponse(
            request, "remake.html", {"active": "/remake", "rows": rows, "status_labels": STATUS_LABELS}
        )


def _new_context(request: Request, session: Session, storyboard_id: int, **extra) -> dict:
    config = request.app.state.config
    storyboard = session.get(Storyboard, storyboard_id)
    if storyboard is None:
        raise HTTPException(404, "没有这份分镜")
    video = session.get(Video, storyboard.video_id)
    doc = storyboard_store.load_version(config, storyboard)
    return {
        "active": "/remake",
        "storyboard": storyboard,
        "video": video,
        "doc": doc,
        "ref": store.storyboard_ref(storyboard),
        "product_shots": sum(1 for shot in doc.shots if shot.product_visible),
        "form": {"product_name": "", "points": ["", "", ""]},
        **extra,
    }


@router.get("/remake/new", response_class=HTMLResponse)
def remake_new(request: Request, storyboard_id: int):
    with Session(request.app.state.engine) as session:
        return request.app.state.templates.TemplateResponse(
            request, "remake_new.html", _new_context(request, session, storyboard_id)
        )


@router.post("/remake")
def remake_create(
    request: Request,
    storyboard_id: int = Form(...),
    product_name: str = Form(""),
    point1: str = Form(""),
    point2: str = Form(""),
    point3: str = Form(""),
):
    config = request.app.state.config
    points = [p.strip() for p in (point1, point2, point3)]
    with Session(request.app.state.engine) as session:
        if not product_name.strip() or not all(points):
            context = _new_context(
                request,
                session,
                storyboard_id,
                error="产品名和三条卖点都要填。",
                form={"product_name": product_name, "points": points},
            )
            return request.app.state.templates.TemplateResponse(request, "remake_new.html", context, status_code=400)
        if session.get(Storyboard, storyboard_id) is None:
            raise HTTPException(404, "没有这份分镜")
        project = Project(storyboard_id=storyboard_id, product_name=product_name.strip(), selling_points=points)
        session.add(project)
        session.commit()
        session.refresh(project)
        store.ensure_dirs(store.project_dir(config, project.id))
        return RedirectResponse(_url(project.id), status_code=303)


# ── 项目页 ──


@router.get("/remake/{project_id}", response_class=HTMLResponse)
def remake_project(request: Request, project_id: int, r: int | None = None, error: str = "", notice: str = ""):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        project = _get_project(session, project_id)
        directory = store.project_dir(config, project_id)
        storyboard, doc = store.load_storyboard(session, config, project)
        video = session.get(Video, storyboard.video_id)
        segments = store.list_segments(session, project_id)
        by_id = {segment.id: segment for segment in segments}
        remake_job, ingest_jobs = _project_jobs(session, project_id)

        assets = []
        for path in store.list_assets(directory):
            job = ingest_jobs.get(path.name)
            assets.append(
                {
                    "name": path.name,
                    "segments": [s for s in segments if s.path == f"assets/{path.name}"],
                    "job": job if job and job.status in (*ACTIVE, JOB_FAILED) else None,
                }
            )
        ingesting = any(a["job"] and a["job"].status in ACTIVE for a in assets)
        remaking = bool(remake_job and remake_job.status in ACTIVE)

        renders = session.exec(select(Render).where(Render.project_id == project_id).order_by(Render.version)).all()
        current_plan = store.load_plan(directory)
        # 默认看什么：最近一次没出成片（先补拍）就看当前规划，否则看最新的成片
        shown: Render | None = None
        if r is not None:
            shown = next((row for row in renders if row.version == r), None)
            if shown is None:
                raise HTTPException(404, f"没有第 {r} 版成片")
        elif renders and project.status != PROJECT_NEEDS_RESHOOT:
            shown = renders[-1]

        if shown is not None:
            stem = shown.path.removesuffix(".mp4")
            plan = store.load_plan(directory, f"{stem}.plan.json")
            shown_copy = store.load_copy(directory, f"{stem}.copy.json")
            report = QCReport.model_validate(shown.qc_report or {})
        else:
            plan, shown_copy, report = current_plan, None, None
        copy_doc = store.load_copy(directory)
        gate = check_gates(plan, doc, config.settings.remake) if plan else None

        items = {item.shot: item for item in plan.timeline} if plan else {}
        gaps = {gap.shot: gap for gap in plan.gaps} if plan else {}
        shot_rows = []
        offset = 0.0
        for shot in doc.shots:
            item = items.get(shot.index)
            shot_rows.append(
                {
                    "shot": shot,
                    "item": item,
                    "gap": gaps.get(shot.index),
                    "segment": by_id.get(item.segment_id) if item and item.segment_id else None,
                    "at": offset if item else None,
                }
            )
            if item:
                offset += item.duration

        publish = None
        if shown is not None:
            publish = session.exec(select(PublishJob).where(PublishJob.render_id == shown.id)).first()

        return request.app.state.templates.TemplateResponse(
            request,
            "remake_project.html",
            {
                "active": "/remake",
                "project": project,
                "code": store.project_code(project_id),
                "status_label": STATUS_LABELS.get(project.status, project.status),
                "storyboard": storyboard,
                "ref": store.storyboard_ref(storyboard),
                "video": video,
                "doc": doc,
                "ref_media": f"/media/{video.local_path}" if video and video.local_path else "",
                "media": f"/media/projects/{store.project_code(project_id)}",
                "assets": assets,
                "segment_count": len(segments),
                "voiceover": store.current_voiceover(directory),
                "remake_job": remake_job if remake_job and remake_job.status in (*ACTIVE, JOB_FAILED) else None,
                "last_result": remake_job.result if remake_job and remake_job.status == "done" else None,
                "busy": ingesting or remaking,
                "ingesting": ingesting,
                "remaking": remaking,
                "renders": renders,
                "shown": shown,
                "latest_version": renders[-1].version if renders else None,
                "plan": plan,
                "gate": gate,
                "shot_rows": shot_rows,
                "report": report,
                "copy": copy_doc,
                "shown_copy": shown_copy,
                "publish": publish,
                "settings": config.settings.remake,
                "llm_is_fake": config.settings.adapters.llm == "fake",
                "asset_accept": ",".join(store.ASSET_SUFFIXES),
                "voice_accept": ",".join(store.VOICE_SUFFIXES),
                "error": error,
                "notice": notice,
            },
        )


# ── 素材与录音 ──


@router.post("/remake/{project_id}/assets")
def remake_upload_assets(request: Request, project_id: int, files: list[UploadFile]):
    config = request.app.state.config
    problems, added = [], 0
    with Session(request.app.state.engine) as session:
        _get_project(session, project_id)
        directory = store.project_dir(config, project_id)
        store.ensure_dirs(directory)
        for upload in files:
            name = store.safe_name(upload.filename or "")
            if Path(name).suffix not in store.ASSET_SUFFIXES:
                problems.append(f"{upload.filename}：只支持 {'、'.join(store.ASSET_SUFFIXES)}")
                continue
            target = store.unique_path(directory / "assets", name)
            with target.open("wb") as out:
                shutil.copyfileobj(upload.file, out)
            try:
                probe(target)
            except VideoError as exc:
                target.unlink(missing_ok=True)
                problems.append(f"{upload.filename}：{exc}")
                continue
            jobs.enqueue(session, "asset_ingest", {"project_id": project_id, "asset": target.name})
            added += 1
    return RedirectResponse(
        _url(project_id, "assets", error="；".join(problems), notice=f"收到 {added} 个素材，正在入库。" if added else ""),
        status_code=303,
    )


@router.post("/remake/{project_id}/assets/delete")
def remake_delete_asset(request: Request, project_id: int, asset: str = Form(...)):
    config = request.app.state.config
    name = Path(asset).name
    with Session(request.app.state.engine) as session:
        _get_project(session, project_id)
        directory = store.project_dir(config, project_id)
        _remake, ingest = _project_jobs(session, project_id)
        if name in ingest and ingest[name].status in ACTIVE:
            return RedirectResponse(_url(project_id, "assets", error=f"{name} 还在入库，等它结束再删。"), status_code=303)
        (directory / "assets" / name).unlink(missing_ok=True)
        store.proxy_path(directory, name).unlink(missing_ok=True)
        shutil.rmtree(store.asset_frames_dir(directory, name), ignore_errors=True)
        rows = session.exec(
            select(AssetSegment).where(AssetSegment.project_id == project_id, AssetSegment.path == f"assets/{name}")
        ).all()
        for row in rows:
            session.delete(row)
        session.commit()
    return RedirectResponse(_url(project_id, "assets"), status_code=303)


@router.post("/remake/{project_id}/voiceover")
def remake_upload_voiceover(request: Request, project_id: int, file: UploadFile):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        _get_project(session, project_id)
    directory = store.project_dir(config, project_id)
    store.ensure_dirs(directory)
    name = store.safe_name(file.filename or "")
    if Path(name).suffix not in store.VOICE_SUFFIXES:
        return RedirectResponse(
            _url(project_id, "voiceover", error=f"录音只支持 {'、'.join(store.VOICE_SUFFIXES)}"), status_code=303
        )
    target = store.unique_path(directory / "vo", name)
    with target.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    try:
        audio_duration(target)
    except VideoError as exc:
        target.unlink(missing_ok=True)
        return RedirectResponse(_url(project_id, "voiceover", error=str(exc)), status_code=303)
    return RedirectResponse(_url(project_id, "voiceover", notice="录音已收到，下次出片时会用上。"), status_code=303)


@router.post("/remake/{project_id}/voiceover/delete")
def remake_delete_voiceover(request: Request, project_id: int):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        _get_project(session, project_id)
    directory = store.project_dir(config, project_id)
    current = store.current_voiceover(directory)
    if current:
        (directory / current).unlink(missing_ok=True)
    return RedirectResponse(_url(project_id, "voiceover"), status_code=303)


# ── 出片、文案 ──


def _enqueue_remake(session: Session, project_id: int, *, feedback: str = "", rewrite_copy: bool = False) -> str | None:
    """排一个出片任务。排不了时返回原因。"""
    remake, ingest = _project_jobs(session, project_id)
    if remake and remake.status in ACTIVE:
        return "已经有一个出片任务在跑了。"
    if any(job.status in ACTIVE for job in ingest.values()):
        return "还有素材在入库，等它们结束再出片。"
    if not store.list_segments(session, project_id):
        return "还没有入库的素材，先上传素材。"
    jobs.enqueue(session, "remake", {"project_id": project_id, "feedback": feedback, "rewrite_copy": rewrite_copy})
    return None


@router.post("/remake/{project_id}/run")
def remake_run(request: Request, project_id: int, rewrite_copy: str = Form("")):
    with Session(request.app.state.engine) as session:
        _get_project(session, project_id)
        # 最新一版是被打回的（比如打回后的重做任务失败了），重新出片时仍然带着那条意见
        latest = session.exec(
            select(Render).where(Render.project_id == project_id).order_by(Render.version.desc())
        ).first()
        feedback = (latest.feedback or "") if latest is not None and latest.approved is False else ""
        problem = _enqueue_remake(session, project_id, feedback=feedback, rewrite_copy=bool(rewrite_copy))
    return RedirectResponse(_url(project_id, error=problem or ""), status_code=303)


@router.post("/remake/{project_id}/copy")
async def remake_save_copy(request: Request, project_id: int):
    """保存我手改的文案。下次出片时生效。"""
    config = request.app.state.config
    form = await request.form()
    with Session(request.app.state.engine) as session:
        project = _get_project(session, project_id)
        storyboard, doc = store.load_storyboard(session, config, project)
    directory = store.project_dir(config, project_id)
    lines = []
    for shot in doc.shots:
        voiceover = str(form.get(f"s{shot.index}.voiceover", "")).strip()
        subtitle = str(form.get(f"s{shot.index}.subtitle", "")).strip()
        if voiceover or subtitle:
            lines.append(CopyLine(shot=shot.index, voiceover=voiceover, subtitle=subtitle))
    hashtags = [tag.strip().lstrip("#") for tag in str(form.get("hashtags", "")).replace(",", " ").split()]
    copy_doc = CopyDoc(
        storyboard=store.storyboard_ref(storyboard),
        title=str(form.get("title", "")).strip(),
        hashtags=[tag for tag in dict.fromkeys(hashtags) if tag],
        lines=lines,
        edited_by_user=True,
    )
    ratio, phrases = copy_overlap(copy_doc, reference_text(doc))
    store.save_copy(directory, copy_doc.model_copy(update={"overlap": round(ratio, 4), "overlap_phrases": phrases}))
    return RedirectResponse(_url(project_id, "copy", notice="文案已保存，下次出片时生效。"), status_code=303)


# ── 审片 ──


def _get_render(session: Session, project_id: int, version: int) -> Render:
    row = session.exec(select(Render).where(Render.project_id == project_id, Render.version == version)).first()
    if row is None:
        raise HTTPException(404, f"没有第 {version} 版成片")
    return row


@router.post("/remake/{project_id}/renders/{version}/approve")
def remake_approve(request: Request, project_id: int, version: int, override: str = Form("")):
    with Session(request.app.state.engine) as session:
        project = _get_project(session, project_id)
        row = _get_render(session, project_id, version)
        report = QCReport.model_validate(row.qc_report or {})
        if report.blocking:
            return RedirectResponse(
                _url(project_id, "review", r=version, error="差异化检查没过，这一版不能通过，只能打回重做。"),
                status_code=303,
            )
        if not report.passed and not override:
            return RedirectResponse(
                _url(project_id, "review", r=version, error="质检有没通过的项。确认仍要通过的话，先勾选“我已看过没通过的项”。"),
                status_code=303,
            )
        row.approved = True
        session.add(row)
        project.status = PROJECT_APPROVED
        session.add(project)
        # 通过就生成一条发布任务，并排一个发布时刻。
        if session.exec(select(PublishJob).where(PublishJob.render_id == row.id)).first() is None:
            publish = PublishJob(render_id=row.id, level="L0", status=PUBLISH_PENDING)
            session.add(publish)
            session.commit()
            # 补上发布内容、账号和发布时刻；真正往外发还要在发布队列里逐条确认
            publish_service.prepare(session, request.app.state.config, publish)
        session.commit()
    return RedirectResponse(
        _url(project_id, "review", r=version, notice=f"第 {version} 版已通过，已生成发布任务。"), status_code=303
    )


@router.post("/remake/{project_id}/renders/{version}/reject")
def remake_reject(
    request: Request, project_id: int, version: int, feedback: str = Form(""), rewrite_copy: str = Form("")
):
    feedback = feedback.strip()
    if not feedback:
        return RedirectResponse(
            _url(project_id, "review", r=version, error="打回要写意见：哪里不行、想怎么改。"), status_code=303
        )
    with Session(request.app.state.engine) as session:
        project = _get_project(session, project_id)
        row = _get_render(session, project_id, version)
        if row.approved:
            return RedirectResponse(
                _url(project_id, "review", r=version, error="这一版已经通过并生成了发布任务，不能再打回。"), status_code=303
            )
        problem = _enqueue_remake(session, project_id, feedback=feedback, rewrite_copy=bool(rewrite_copy))
        if problem:
            return RedirectResponse(_url(project_id, "review", r=version, error=problem), status_code=303)
        row.approved = False
        row.feedback = feedback
        session.add(row)
        project.status = PROJECT_REJECTED
        session.add(project)
        session.commit()
    return RedirectResponse(_url(project_id, notice=f"第 {version} 版已打回，正在带着意见重新规划。"), status_code=303)


@router.get("/remake/{project_id}/reshoot.md")
def remake_reshoot_list(request: Request, project_id: int):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        project = _get_project(session, project_id)
        _storyboard, doc = store.load_storyboard(session, config, project)
        product = project.product_name
    plan = store.load_plan(store.project_dir(config, project_id))
    if plan is None:
        raise HTTPException(404, "这个项目还没有规划")
    code = store.project_code(project_id)
    return Response(
        reshoot_markdown(plan, doc, f"{product}（{code}）"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="reshoot-{code}.md"'},
    )
