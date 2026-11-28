"""发布的两个后台任务和定时：publish_push（把一条发出去）、publish_poll（查一次结果）。

任务参数：{"publish_job_id": publish_jobs 的 id}
这两个任务不靠 worker 的“失败重试 3 次”：重试、推迟、标记失败都由 service.push / service.poll
自己记在 publish_jobs 上，所以处理函数总是正常返回。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session

from app.config import AppConfig
from app.db.models import PublishJob, utcnow
from app.jobs import JobContext, register
from app.tiktok import get_tiktok

from . import service

TICK_SECONDS = 30


@register("publish_push")
def publish_push_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    with Session(ctx.engine) as session:
        job = session.get(PublishJob, payload["publish_job_id"])
        if job is None:
            return {"outcome": "missing"}
        return {"outcome": service.push(session, ctx.config, job, get_tiktok(ctx.config), utcnow())}


@register("publish_poll")
def publish_poll_job(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    with Session(ctx.engine) as session:
        job = session.get(PublishJob, payload["publish_job_id"])
        if job is None:
            return {"outcome": "missing"}
        return {"outcome": service.poll(session, ctx.config, job, get_tiktok(ctx.config), utcnow())}


def add_to_scheduler(scheduler, engine: Engine, config: AppConfig) -> None:
    """让定时器每隔一会儿看一眼发布队列（定时器跑在 worker 进程里，和每日选片共用一个）。"""
    scheduler.add_job(
        service.tick, "interval", seconds=TICK_SECONDS, args=[engine, config], id="publish_tick", coalesce=True, max_instances=1
    )
