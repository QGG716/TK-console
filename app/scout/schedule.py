"""每日选片的定时：按人设的时区（America/Los_Angeles）在 run_at 触发一次；错过的那次在下次启动时补跑。

定时器跑在 worker 进程里，到点只做一件事：往 jobs 表里排一个 scout_run 任务。
一天（洛杉矶日期）只排一次：排之前先看这一天有没有排过，所以重启、补跑、手动触发都不会重复。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import Engine
from sqlmodel import Session, select

from app import jobs
from app.config import AppConfig, Persona
from app.db.models import Job, utcnow

log = logging.getLogger("scout")

JOB_TYPE = "scout_run"


def run_time(persona: Persona) -> time:
    hour, minute = persona.run_at.split(":")
    return time(int(hour), int(minute))


def due_date(now: datetime, persona: Persona) -> date:
    """到 now 为止最近一次该跑的选片是哪一天的（洛杉矶日期）：今天的点过了就是今天，没过就是昨天。"""
    local = now.astimezone(ZoneInfo(persona.timezone))
    return local.date() if local.time() >= run_time(persona) else local.date() - timedelta(days=1)


def next_run(now: datetime, persona: Persona) -> datetime:
    """下一次到点的时刻（带洛杉矶时区）。"""
    zone = ZoneInfo(persona.timezone)
    local = now.astimezone(zone)
    today = datetime.combine(local.date(), run_time(persona), zone)
    return today if local < today else datetime.combine(local.date() + timedelta(days=1), run_time(persona), zone)


def find_run(session: Session, run_date: date) -> Job | None:
    """这一天按计划该跑的那次选片任务（不管排队、进行中、完成还是失败）；没排过返回 None。

    我在收藏夹页手动点的“现在跑一次”不算：它不占每天定时的那一次。
    """
    wanted = run_date.isoformat()
    for job in session.exec(select(Job).where(Job.type == JOB_TYPE).order_by(Job.id.desc()).limit(400)):
        payload = job.payload or {}
        if payload.get("date") == wanted and payload.get("trigger") != "manual":
            return job
    return None


def enqueue_run(session: Session, run_date: date, trigger: str) -> Job | None:
    """给这一天排一个选片任务。已经排过就不再排，返回 None。"""
    if find_run(session, run_date) is not None:
        return None
    return jobs.enqueue(session, JOB_TYPE, {"date": run_date.isoformat(), "trigger": trigger})


def catch_up(engine: Engine, config: AppConfig, now: datetime | None = None) -> Job | None:
    """启动时调用：最近一次该跑的那天如果没跑过，就补排一个。"""
    run_date = due_date(now or utcnow(), config.persona)
    with Session(engine) as session:
        job = enqueue_run(session, run_date, "catch_up")
    if job is not None:
        log.info("补跑 %s 的选片（任务 #%s）", run_date, job.id)
    return job


def fire(engine: Engine, config: AppConfig, now: datetime | None = None) -> Job | None:
    """到点时调用：给今天（洛杉矶日期）排一个选片任务。"""
    run_date = due_date(now or utcnow(), config.persona)
    with Session(engine) as session:
        job = enqueue_run(session, run_date, "schedule")
    if job is not None:
        log.info("到点了，排上 %s 的选片（任务 #%s）", run_date, job.id)
    return job


def trigger(persona: Persona) -> CronTrigger:
    at = run_time(persona)
    return CronTrigger(hour=at.hour, minute=at.minute, timezone=ZoneInfo(persona.timezone))


def start_scheduler(engine: Engine, config: AppConfig) -> BackgroundScheduler:
    """启动定时器（后台线程）。调用方负责在退出时 shutdown。"""
    scheduler = BackgroundScheduler(timezone=ZoneInfo(config.persona.timezone))
    scheduler.add_job(
        fire,
        trigger(config.persona),
        args=[engine, config],
        id=JOB_TYPE,
        coalesce=True,
        misfire_grace_time=3600,  # 电脑睡了一会儿、晚了不到一小时醒来，照样触发
    )
    scheduler.start()
    return scheduler
