"""后台任务队列：jobs 表的入队、处理函数登记、状态统计。

处理函数用 @register("类型名") 登记，签名是 handler(payload, ctx) -> dict | None。
返回值写进 jobs.result；抛异常算一次失败，由 worker 决定重试还是标记失败。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, func
from sqlmodel import Session, select

from app.config import AppConfig
from app.db.models import JOB_STATUSES, Job, utcnow


@dataclass
class JobContext:
    """处理函数拿到的上下文：配置、数据库、以及写回进度的方法。"""

    job_id: int
    engine: Engine
    config: AppConfig

    def set_progress(self, fraction: float, stage: str | None = None) -> None:
        """写回进度（0–1）。stage 是给人看的当前步骤，执行期间暂存在 result 里。"""
        with Session(self.engine) as session:
            job = session.get(Job, self.job_id)
            if job is not None:
                job.progress = max(0.0, min(1.0, fraction))
                if stage is not None:
                    job.result = {"stage": stage}
                job.updated_at = utcnow()
                session.add(job)
                session.commit()


Handler = Callable[[dict[str, Any], JobContext], dict[str, Any] | None]

HANDLERS: dict[str, Handler] = {}


def register(job_type: str) -> Callable[[Handler], Handler]:
    def decorator(func_: Handler) -> Handler:
        HANDLERS[job_type] = func_
        return func_

    return decorator


def enqueue(session: Session, job_type: str, payload: dict[str, Any] | None = None) -> Job:
    job = Job(type=job_type, payload=payload or {})
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


def status_counts(session: Session) -> dict[str, int]:
    """各状态的任务数；没有任务的状态也给 0。"""
    counts = dict.fromkeys(JOB_STATUSES, 0)
    for status, n in session.exec(select(Job.status, func.count()).group_by(Job.status)):
        counts[status] = n
    return counts


@register("echo")
def echo(payload: dict[str, Any], ctx: JobContext) -> dict[str, Any]:
    """示例任务：把收到的参数原样写回结果，用来验证队列和 worker 是通的。"""
    ctx.set_progress(1.0)
    return {"echo": payload}
