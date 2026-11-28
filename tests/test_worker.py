from __future__ import annotations

import pytest
from sqlmodel import Session

from app import jobs
from app.db.models import JOB_DONE, JOB_FAILED, JOB_QUEUED, JOB_RUNNING, Job
from app.worker import recover_stale, run_once


@pytest.fixture
def temp_handler():
    """临时登记一个处理函数，测试结束后拿掉。"""
    added = []

    def add(job_type, func):
        jobs.HANDLERS[job_type] = func
        added.append(job_type)

    yield add
    for job_type in added:
        jobs.HANDLERS.pop(job_type, None)


def _get(engine, job_id) -> Job:
    with Session(engine) as session:
        return session.get(Job, job_id)


def _enqueue(engine, job_type, payload=None) -> int:
    with Session(engine) as session:
        return jobs.enqueue(session, job_type, payload).id


def test_echo_job_runs_from_queue_to_done(engine, config):
    job_id = _enqueue(engine, "echo", {"message": "hi", "n": 3})
    assert _get(engine, job_id).status == JOB_QUEUED

    assert run_once(engine, config) is True

    job = _get(engine, job_id)
    assert job.status == JOB_DONE
    assert job.result == {"echo": {"message": "hi", "n": 3}}
    assert job.attempts == 1
    assert job.error is None
    assert job.progress == 1.0

    assert run_once(engine, config) is False  # 队列空了


def test_jobs_run_in_order(engine, config, temp_handler):
    seen = []
    temp_handler("record", lambda payload, ctx: seen.append(payload["n"]))
    for n in (1, 2, 3):
        _enqueue(engine, "record", {"n": n})
    while run_once(engine, config):
        pass
    assert seen == [1, 2, 3]


def test_failing_job_is_retried_three_times_then_failed(engine, config, temp_handler):
    calls = []

    def boom(payload, ctx):
        calls.append(1)
        raise RuntimeError("磁盘满了")

    temp_handler("boom", boom)
    job_id = _enqueue(engine, "boom")

    assert config.settings.worker.max_attempts == 3
    for expected_attempts, expected_status in [(1, JOB_QUEUED), (2, JOB_QUEUED), (3, JOB_FAILED)]:
        assert run_once(engine, config) is True
        job = _get(engine, job_id)
        assert (job.attempts, job.status) == (expected_attempts, expected_status)
        assert job.error.startswith("RuntimeError: 磁盘满了")

    assert run_once(engine, config) is False  # 失败的任务不会再被取走
    assert len(calls) == 3


def test_job_that_fails_once_then_succeeds(engine, config, temp_handler):
    state = {"n": 0}

    def flaky(payload, ctx):
        state["n"] += 1
        if state["n"] == 1:
            raise TimeoutError("网络抖了一下")
        return {"ok": True}

    temp_handler("flaky", flaky)
    job_id = _enqueue(engine, "flaky")
    run_once(engine, config)
    run_once(engine, config)

    job = _get(engine, job_id)
    assert job.status == JOB_DONE
    assert job.attempts == 2
    assert job.result == {"ok": True}
    assert job.error is None


def test_unknown_job_type_fails_with_clear_error(engine, config):
    job_id = _enqueue(engine, "no_such_type")
    while run_once(engine, config):
        pass
    job = _get(engine, job_id)
    assert job.status == JOB_FAILED
    assert "no_such_type" in job.error


def test_handler_can_report_progress(engine, config, temp_handler):
    observed = []

    def halfway(payload, ctx):
        ctx.set_progress(0.5)
        observed.append((_get(engine, ctx.job_id).progress, _get(engine, ctx.job_id).status))
        return None

    temp_handler("halfway", halfway)
    job_id = _enqueue(engine, "halfway")
    run_once(engine, config)
    assert observed == [(0.5, JOB_RUNNING)]
    assert _get(engine, job_id).progress == 1.0


def test_stale_running_jobs_are_recovered_on_start(engine, config):
    with Session(engine) as session:
        retryable = Job(type="echo", status=JOB_RUNNING, attempts=1)
        exhausted = Job(type="echo", status=JOB_RUNNING, attempts=3)
        session.add_all([retryable, exhausted])
        session.commit()
        retryable_id, exhausted_id = retryable.id, exhausted.id

    assert recover_stale(engine, config) == 2
    assert _get(engine, retryable_id).status == JOB_QUEUED
    assert _get(engine, exhausted_id).status == JOB_FAILED

    run_once(engine, config)
    assert _get(engine, retryable_id).status == JOB_DONE


def test_status_counts_include_zeroes(engine, config):
    _enqueue(engine, "echo")
    _enqueue(engine, "echo")
    run_once(engine, config)
    with Session(engine) as session:
        assert jobs.status_counts(session) == {"queued": 1, "running": 0, "done": 1, "failed": 0}
