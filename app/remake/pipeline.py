"""把翻拍的各步串成 remake 后台任务：规划 → 把关 → AI 辅助镜头 → 文案 → 合成 → 质检。

任务参数：{"project_id": 项目 id, "feedback": 打回时写的意见（可无）, "rewrite_copy": 是否重写文案（可无）}

把关不过（缺口超过三成，或 AI 镜头占比超限）时不生成、不出片：任务正常结束，项目标为“先补拍”，
edit_plan.json 和补拍清单照常写出来。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from app.db.models import (
    PROJECT_NEEDS_RESHOOT,
    PROJECT_REVIEW,
    Project,
    Render,
)
from app.gen import get_generator
from app.jobs import JobContext, register
from app.llm import get_llm

from . import store
from .copy import apply_copy, write_copy
from .gaps import check_gates, fill_ai_gaps
from .plan import make_plan
from .qc import run_qc
from .render import render


@register("remake")
def remake_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    config = ctx.config
    settings = config.settings.remake
    project_id = payload["project_id"]
    feedback = (payload.get("feedback") or "").strip()
    llm = get_llm(config)

    with Session(ctx.engine) as session:
        project = session.get(Project, project_id)
        if project is None:
            raise ValueError(f"没有 id 为 {project_id} 的翻拍项目")
        product_name, selling_points = project.product_name, list(project.selling_points or [])
        storyboard, doc = store.load_storyboard(session, config, project)
        storyboard_ref = store.storyboard_ref(storyboard)
        reference_dir = store.reference_frames_dir(session, config, storyboard)
        segments = store.list_segments(session, project_id)
        for segment in segments:
            session.expunge(segment)
    if not segments:
        raise ValueError("这个项目还没有入库的素材")

    directory = store.project_dir(config, project_id)
    store.ensure_dirs(directory)

    # 1. 规划（只读分镜 JSON 和片段标签）
    ctx.set_progress(0.03, "规划：为每个镜头选素材")
    plan = make_plan(
        doc=doc,
        storyboard_ref=storyboard_ref,
        project_code=store.project_code(project_id),
        product_name=product_name,
        selling_points=selling_points,
        segments=segments,
        llm=llm,
        feedback=feedback,
        previous=store.load_plan(directory) if feedback else None,
    )
    voiceover = store.current_voiceover(directory)
    plan = apply_copy(plan, None, voiceover)
    store.save_plan(directory, plan)

    # 2. 把关：超限就不生成、不出片
    gate = check_gates(plan, doc, settings)
    if not gate.ok:
        _set_status(ctx, project_id, PROJECT_NEEDS_RESHOOT)
        return {
            "rendered": False,
            "reasons": gate.reasons,
            "gap_ratio": round(gate.gap_ratio, 4),
            "ai_ratio": round(gate.ai_ratio, 4),
        }

    # 3. AI 辅助镜头（只补不出现产品的缺口）
    ctx.set_progress(0.12, "生成 AI 辅助镜头")
    plan = fill_ai_gaps(plan, doc, settings, get_generator(config), directory)

    # 4. 文案：已有的沿用（录音是照着它念的），没有或要求重写时才写
    copy_doc = store.load_copy(directory)
    if copy_doc is None or copy_doc.storyboard != storyboard_ref or payload.get("rewrite_copy"):
        ctx.set_progress(0.20, "写文案")
        copy_doc = write_copy(
            llm,
            doc=doc,
            plan=plan,
            segments=segments,
            product_name=product_name,
            selling_points=selling_points,
            max_overlap=settings.copy_overlap_max,
            has_voiceover=voiceover is not None,
            feedback=feedback,
        )
        store.save_copy(directory, copy_doc)
    plan = apply_copy(plan, copy_doc, voiceover)
    store.save_plan(directory, plan)

    # 5. 合成（只读 edit_plan.json 和项目目录里的文件）
    with Session(ctx.engine) as session:
        current = session.exec(select(func.max(Render.version)).where(Render.project_id == project_id)).one()
    version = (current or 0) + 1
    relative = store.render_name(version)
    result = render(
        plan,
        directory,
        directory / relative,
        settings,
        progress=lambda fraction, stage: ctx.set_progress(0.28 + 0.52 * fraction, stage),
    )
    stem = relative.removesuffix(".mp4")
    store.save_plan(directory, plan, f"{stem}.plan.json")
    store.save_copy(directory, copy_doc, f"{stem}.copy.json")

    # 6. 质检
    ctx.set_progress(0.84, "质检")
    reference_frames = [reference_dir / name for shot in doc.shots for name in shot.frames]
    report = run_qc(
        render=result.path,
        plan=plan,
        cues=result.cues,
        voiceover_overrun=result.voiceover_overrun,
        reference_frames=[path for path in reference_frames if path.is_file()],
        copy_doc=copy_doc,
        segments=segments,
        product_name=product_name,
        selling_points=selling_points,
        rules=config.qc_rules.rules,
        settings=settings,
        llm=llm,
        frames_dir=directory / f"{stem}.qc",
    )

    with Session(ctx.engine) as session:
        row = Render(project_id=project_id, version=version, path=relative, qc_report=report.model_dump())
        session.add(row)
        project = session.get(Project, project_id)
        project.status = PROJECT_REVIEW
        session.add(project)
        session.commit()
        session.refresh(row)
        return {
            "rendered": True,
            "render_id": row.id,
            "version": version,
            "qc_passed": report.passed,
            "gap_ratio": round(gate.gap_ratio, 4),
            "ai_ratio": round(gate.ai_ratio, 4),
        }


def _set_status(ctx: JobContext, project_id: int, status: str) -> None:
    with Session(ctx.engine) as session:
        project = session.get(Project, project_id)
        project.status = status
        session.add(project)
        session.commit()
