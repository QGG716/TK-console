"""分镜页：手动导入、拆解进度、分镜表、合并 / 拆分 / 改字段 / 存新版本、导出 Markdown。"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlmodel import Session, select

from app import jobs
from app.db.models import JOB_FAILED, JOB_QUEUED, JOB_RUNNING, Job, Storyboard, Video
from app.storyboard import edit, store
from app.storyboard.export import to_markdown
from app.storyboard.importer import ALLOWED_SUFFIXES, LABELS, import_video
from app.storyboard.probe import VideoError
from app.storyboard.schema import ROLES, SHOT_SIZES, StoryboardDoc
from app.storyboard.transcribe import speech_by_shot

router = APIRouter()

TEXT_FIELDS = ("camera", "subject_action", "on_screen_text", "speech", "audio", "remake_note")


def _latest_jobs(session: Session) -> dict[int, Job]:
    """每条视频最近的一个拆解任务。"""
    latest: dict[int, Job] = {}
    for job in session.exec(select(Job).where(Job.type == "storyboard").order_by(Job.id.desc()).limit(500)):
        video_id = (job.payload or {}).get("video_id")
        if video_id is not None and video_id not in latest:
            latest[video_id] = job
    return latest


def _rows(request: Request, session: Session) -> list[dict]:
    config = request.app.state.config
    job_by_video = _latest_jobs(session)
    versions: dict[int, Storyboard] = {}
    for sb in session.exec(select(Storyboard).order_by(Storyboard.version)):
        versions[sb.video_id] = sb  # 留下每条视频的最新版本

    rows = []
    videos = session.exec(select(Video).where(Video.local_path.is_not(None)).order_by(Video.id.desc())).all()
    for video in videos:
        latest = versions.get(video.id)
        doc = None
        if latest is not None:
            try:
                doc = store.load_version(config, latest)
            except (OSError, ValueError):
                doc = None
        job = job_by_video.get(video.id)
        rows.append(
            {
                "video": video,
                "code": store.video_code(video.id),
                "label": LABELS.get(video.label, "未分类"),
                "doc": doc,
                "version": latest.version if latest else None,
                "thumb": f"/media/{video.local_path}/frames/{doc.shots[0].frames[0]}"
                if doc and doc.shots[0].frames
                else None,
                "job": job if job and job.status in (JOB_QUEUED, JOB_RUNNING, JOB_FAILED) else None,
            }
        )
    return rows


def _list_context(request: Request, session: Session, **extra) -> dict:
    rows = _rows(request, session)
    return {
        "active": "/storyboards",
        "rows": rows,
        "busy": any(r["job"] and r["job"].status in (JOB_QUEUED, JOB_RUNNING) for r in rows),
        "labels": LABELS,
        "accept": ",".join(ALLOWED_SUFFIXES),
        "llm_is_fake": request.app.state.config.settings.adapters.llm == "fake",
        **extra,
    }


@router.get("/storyboards", response_class=HTMLResponse)
def storyboards_page(request: Request):
    with Session(request.app.state.engine) as session:
        return request.app.state.templates.TemplateResponse(
            request, "storyboards.html", _list_context(request, session)
        )


@router.get("/partials/storyboards", response_class=HTMLResponse)
def storyboards_partial(request: Request):
    with Session(request.app.state.engine) as session:
        return request.app.state.templates.TemplateResponse(
            request, "partials/storyboard_list.html", _list_context(request, session)
        )


@router.post("/storyboards/import")
def storyboards_import(
    request: Request,
    file: UploadFile,
    label: str = Form(...),
    caption: str = Form(""),
):
    config = request.app.state.config
    filename = Path(file.filename or "").name
    # 先落到 data/ 下的临时文件（和库在同一个盘上，之后直接改名移入）
    with tempfile.NamedTemporaryFile(dir=config.data_dir, prefix=".upload-", delete=False) as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = Path(tmp.name)

    with Session(request.app.state.engine) as session:
        try:
            import_video(session, config, file=tmp_path, filename=filename, label=label, caption=caption)
        except VideoError as exc:
            tmp_path.unlink(missing_ok=True)
            return request.app.state.templates.TemplateResponse(
                request, "storyboards.html", _list_context(request, session, error=str(exc)), status_code=400
            )
    return RedirectResponse("/storyboards", status_code=303)


# ── 单条视频的分镜 ──


def _get_video(session: Session, video_id: int) -> Video:
    video = session.get(Video, video_id)
    if video is None or not video.local_path:
        raise HTTPException(404, "没有这条视频")
    return video


def _detail_url(video_id: int, **params) -> str:
    query = "&".join(f"{k}={quote(str(v))}" for k, v in params.items() if v not in (None, ""))
    return f"/storyboards/{video_id}" + (f"?{query}" if query else "")


@router.get("/storyboards/{video_id}", response_class=HTMLResponse)
def storyboard_detail(request: Request, video_id: int, v: int | None = None, error: str = "", saved: int = 0):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        video = _get_video(session, video_id)
        directory = store.video_dir(config, video)
        versions = store.list_versions(session, video_id)
        job = _latest_jobs(session).get(video_id)

        draft = store.load_draft(directory)
        shown = store.get_version(session, video_id, v) if versions else None
        if v is not None and shown is None:
            raise HTTPException(404, f"没有第 {v} 版")
        doc = draft or (store.load_version(config, shown) if shown else None)

        return request.app.state.templates.TemplateResponse(
            request,
            "storyboard_detail.html",
            {
                "active": "/storyboards",
                "video": video,
                "code": store.video_code(video.id),
                "label": LABELS.get(video.label, "未分类"),
                "media": f"/media/{video.local_path}",
                "has_proxy": (directory / "proxy.mp4").is_file(),
                "doc": doc,
                "is_draft": draft is not None,
                "versions": versions,
                "shown_version": shown.version if shown else None,
                "shown_id": shown.id if shown else None,
                "latest_version": versions[-1].version if versions else None,
                "job": job if job and job.status in (JOB_QUEUED, JOB_RUNNING, JOB_FAILED) else None,
                "busy": bool(job and job.status in (JOB_QUEUED, JOB_RUNNING)),
                "shot_sizes": SHOT_SIZES,
                "roles": ROLES,
                "error": error,
                "saved": saved,
                "llm_is_fake": config.settings.adapters.llm == "fake",
            },
        )


def _apply_form(doc: StoryboardDoc, form) -> StoryboardDoc:
    """把表单里所有镜头的字段和整体结构写回分镜。"""
    if str(form.get("shot_count", "")) != str(doc.shot_count):
        raise edit.EditError("页面上的镜头数和当前分镜对不上，请刷新页面后重试")
    changes: dict[int, dict] = {}
    for shot in doc.shots:
        prefix = f"s{shot.index}."
        patch = {name: str(form.get(prefix + name, "")).strip() for name in TEXT_FIELDS}
        patch["shot_size"] = str(form.get(prefix + "shot_size", shot.shot_size))
        patch["role"] = str(form.get(prefix + "role", shot.role))
        patch["product_visible"] = form.get(prefix + "product_visible") is not None
        changes[shot.index] = patch
    structure = {name: str(form.get(name, "")).strip() for name in ("hook_type", "pacing", "summary")}
    return edit.update_fields(doc, changes, structure)


def _segments_from_roles(doc: StoryboardDoc) -> list[str]:
    segments: list[str] = []
    for shot in doc.shots:
        if not segments or segments[-1] != shot.role:
            segments.append(shot.role)
    return segments


@router.post("/storyboards/{video_id}/edit")
async def storyboard_edit(request: Request, video_id: int):
    """一个表单、四种操作（action）：save 保存为新版本；merge:N 与下一镜合并；split:N 拆分；discard 放弃草稿。

    合并和拆分先落在草稿里，点“保存为新版本”才生成新版本。每次提交都带着全部字段，改过的内容不会丢。
    """
    config = request.app.state.config
    form = await request.form()
    action = str(form.get("action", ""))
    base = form.get("base_version")

    with Session(request.app.state.engine) as session:
        video = _get_video(session, video_id)
        directory = store.video_dir(config, video)

        if action == "discard":
            store.discard_draft(directory)
            return RedirectResponse(_detail_url(video_id), status_code=303)

        draft = store.load_draft(directory)
        if draft is not None:
            doc = draft
        else:
            shown = store.get_version(session, video_id, int(base) if base else None)
            if shown is None:
                raise HTTPException(404, "这条视频还没有分镜")
            doc = store.load_version(config, shown)

        try:
            doc = _apply_form(doc, form)
            if action == "save":
                doc = doc.model_copy(
                    update={"structure": doc.structure.model_copy(update={"segments": _segments_from_roles(doc)})}
                )
                doc = store.fill_missing_frames(directory, doc)
                row = store.save_version(session, config, video, doc, edited_by_user=True)
                store.discard_draft(directory)
                return RedirectResponse(_detail_url(video_id, saved=row.version), status_code=303)

            kind, _, number = action.partition(":")
            index = int(number) if number.isdigit() else 0
            if kind == "merge":
                doc = edit.merge_with_next(doc, index)
            elif kind == "split":
                raw = str(form.get(f"s{index}.split_at", "")).strip()
                try:
                    at = float(raw)
                except ValueError:
                    raise edit.EditError("请先填拆分点的时间（秒）") from None
                doc = edit.split_at(doc, index, at)
                # 两段的口播按转写的时间戳重新分配
                words = store.load_transcript(directory).words
                if words:
                    pieces = doc.shots[index - 1 : index + 1]
                    texts = speech_by_shot(
                        [w for w in words if pieces[0].start <= (w.start + w.end) / 2 < pieces[1].end],
                        [(p.start, p.end) for p in pieces],
                    )
                    shots = list(doc.shots)
                    for piece, text in zip(pieces, texts):
                        shots[piece.index - 1] = piece.model_copy(update={"speech": text})
                    doc = doc.model_copy(update={"shots": shots})
            else:
                raise edit.EditError("不认识的操作")

            doc = store.fill_missing_frames(directory, doc)
            store.save_draft(directory, doc)
            return RedirectResponse(_detail_url(video_id) + f"#shot-{index}", status_code=303)
        except (edit.EditError, VideoError) as exc:
            return RedirectResponse(_detail_url(video_id, v=base, error=str(exc)), status_code=303)


@router.post("/storyboards/{video_id}/rerun")
def storyboard_rerun(request: Request, video_id: int):
    """重新拆解一遍，结果存成新版本（比如把模型从 fake 换成真的之后）。"""
    with Session(request.app.state.engine) as session:
        _get_video(session, video_id)
        job = _latest_jobs(session).get(video_id)
        if not (job and job.status in (JOB_QUEUED, JOB_RUNNING)):
            jobs.enqueue(session, "storyboard", {"video_id": video_id})
    return RedirectResponse(_detail_url(video_id), status_code=303)


@router.get("/storyboards/{video_id}/export.md")
def storyboard_export(request: Request, video_id: int, v: int | None = None):
    config = request.app.state.config
    with Session(request.app.state.engine) as session:
        video = _get_video(session, video_id)
        shown = store.get_version(session, video_id, v)
        if shown is None:
            raise HTTPException(404, "没有这个版本的分镜")
        doc = store.load_version(config, shown)
        code = store.video_code(video.id)
        markdown = to_markdown(doc, title=f"{video.caption or code}（第 {shown.version} 版）")
    filename = f"storyboard-{code}-v{shown.version}.md"
    return Response(
        markdown,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
