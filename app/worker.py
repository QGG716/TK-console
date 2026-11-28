"""后台任务进程：轮询 jobs 表，按 type 分发给登记的处理函数。

启动：uv run python -m app.worker

规则：
- 一次取一条最早的排队任务，标为 running 并把 attempts 加一。
- 处理函数抛异常：把错误写进 error；没到尝试上限就放回队列，到了就标为 failed。
- 启动时把上次异常退出留下的 running 任务按同样规则放回队列或标为失败。
- 假定只有一个 worker 进程。
"""

from __future__ import annotations

import logging
import signal
import time
import traceback

from sqlalchemy import Engine, update
from sqlmodel import Session, select

import app.publish.jobs  # noqa: F401  导入后 publish_push、publish_poll 任务才登记
import app.remake.ingest  # noqa: F401  asset_ingest 任务
import app.remake.pipeline  # noqa: F401  remake 任务
import app.scout.pipeline  # noqa: F401  scout_run、scout_score 任务
import app.storyboard.pipeline  # noqa: F401  storyboard 任务
from app import jobs
from app.config import AppConfig, ConfigError, load_config
from app.db import init_db, make_engine
from app.db.models import JOB_DONE, JOB_FAILED, JOB_QUEUED, JOB_RUNNING, Job, utcnow
from app.scout import schedule

log = logging.getLogger("worker")



def _claim_next(engine: Engine) -> int | None:
    """原子地认领一条排队任务，返回它的 id；队列空时返回 None。"""
    oldest_queued = select(Job.id).where(Job.status == JOB_QUEUED).order_by(Job.id).limit(1).scalar_subquery()
    claim = (
        update(Job)
        .where(Job.id == oldest_queued)
        .values(status=JOB_RUNNING, attempts=Job.attempts + 1, updated_at=utcnow())
        .returning(Job.id)
    )
    with engine.begin() as conn:
        row = conn.execute(claim).first()
    return row[0] if row else None


def _finish(engine: Engine, job_id: int, *, result: dict | None, error: str | None, max_attempts: int) -> str:
    with Session(engine) as session:
        job = session.get(Job, job_id)
        if error is None:
            job.status = JOB_DONE
            job.result = result
            job.error = None
            job.progress = 1.0
        else:
            job.error = error
            job.status = JOB_QUEUED if job.attempts < max_attempts else JOB_FAILED
        job.updated_at = utcnow()
        session.add(job)
        session.commit()
        return job.status


def run_once(engine: Engine, config: AppConfig) -> bool:
    """处理一条任务。队列里有任务返回 True，空的返回 False。"""
    job_id = _claim_next(engine)
    if job_id is None:
        return False

    with Session(engine) as session:
        job = session.get(Job, job_id)
        job_type, payload, attempt = job.type, dict(job.payload or {}), job.attempts

    max_attempts = config.settings.worker.max_attempts
    handler = jobs.HANDLERS.get(job_type)
    result, error = None, None
    if handler is None:
        error = f"没有登记类型为 {job_type!r} 的处理函数"
    else:
        try:
            result = handler(payload, jobs.JobContext(job_id=job_id, engine=engine, config=config))
        except Exception as exc:  # 任何失败都记到任务上，worker 自己不能倒
            tail = traceback.format_exc(limit=6)[-1500:]
            error = f"{type(exc).__name__}: {exc}\n{tail}"

    status = _finish(engine, job_id, result=result, error=error, max_attempts=max_attempts)
    if error is None:
        log.info("任务 #%s (%s) 完成", job_id, job_type)
    else:
        first_line = error.splitlines()[0]
        log.warning("任务 #%s (%s) 第 %s/%s 次失败 → %s：%s", job_id, job_type, attempt, max_attempts, status, first_line)
    return True


def recover_stale(engine: Engine, config: AppConfig) -> int:
    """worker 上次异常退出时留下的 running 任务：没到上限放回队列，到了标为失败。"""
    max_attempts = config.settings.worker.max_attempts
    with Session(engine) as session:
        stale = session.exec(select(Job).where(Job.status == JOB_RUNNING)).all()
        for job in stale:
            job.error = "worker 在任务执行中退出"
            job.status = JOB_QUEUED if job.attempts < max_attempts else JOB_FAILED
            job.updated_at = utcnow()
            session.add(job)
        session.commit()
        return len(stale)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        config = load_config()
    except ConfigError as exc:
        raise SystemExit(f"配置错误：{exc}") from None
    config.ensure_dirs()
    engine = make_engine(config.db_path)
    init_db(engine)

    stopping = False

    def _stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    recovered = recover_stale(engine, config)
    if recovered:
        log.info("接管了 %s 条上次没跑完的任务", recovered)
    log.info("worker 已启动，已登记的任务类型：%s", ", ".join(sorted(jobs.HANDLERS)))

    # 每日选片：错过的那次先补上，再按洛杉矶时间定时
    schedule.catch_up(engine, config)
    scheduler = schedule.start_scheduler(engine, config)
    app.publish.jobs.add_to_scheduler(scheduler, engine, config)  # 发布队列：到点推送、轮询结果
    upcoming = schedule.next_run(utcnow(), config.persona)
    log.info("下一次选片：%s（%s）", upcoming.strftime("%Y-%m-%d %H:%M"), config.persona.timezone)

    poll = config.settings.worker.poll_seconds
    try:
        while not stopping:
            if not run_once(engine, config):
                time.sleep(poll)
    finally:
        scheduler.shutdown(wait=False)
    log.info("worker 已停止")


if __name__ == "__main__":
    main()
