"""发布队列：publish_jobs 按“待发布 → 已推送 → 已发布 / 失败”流转。

一条发布任务的一生：
1. 成片在翻拍工作台被通过时生成，状态“待发布”。系统给它排一个发布时刻（见 slots.py）。
2. 使用者在发布队列页逐条确认。**没确认的任何东西都不会往外发。**
   - L0 手动：确认时把材料写到 data/outbox/，状态变“已推送”；自己发完回来点“已手动发布”。
   - L1 草稿箱：到了排的时刻，worker 把成片推到账号收件箱，状态“已推送”；在 App 里发完后变“已发布”。
   - L2 公开直发 / L3 带货直发：到点由 worker 调接口发布，轮询到结果后变“已发布”。
3. 失败自动重试，最多 MAX_ATTEMPTS 次；仍失败标为“失败”，在页面上提示，可以手动重试。
   被限流、或平台说这个账号今天发得太多时，只是推迟，不算失败。

publish_jobs.details 里记的东西：
    title, hashtags, product_name, is_aigc      发布内容，生成任务时从成片的文案和质检结果里取
    project_id, render_version, video           是哪个项目的哪一版；video 是成片相对 data/ 的路径
    options                                     L2 确认页上选的可见范围、互动、商业内容披露
    product_id                                  L3 要挂的商品编号
    outbox                                      L0 写出去的目录（相对 data/）
    attempts, next_try_at                       推送试了几次、下次什么时候再试
    remote_status, next_poll_at                 平台那边的状态（processing / inbox）、下次什么时候查
    pushed_at, pushed_day, published_at         推送和发布的时刻；pushed_day 是洛杉矶日期，算每日上限用
    note                                        给使用者看的一句最新情况
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Engine
from sqlmodel import Session, select

from app import jobs
from app.config import AppConfig
from app.db.models import (
    PUBLISH_FAILED,
    PUBLISH_PENDING,
    PUBLISH_PUBLISHED,
    PUBLISH_PUSHED,
    Project,
    PublishJob,
    Render,
    utcnow,
)
from app.remake import store as remake_store
from app.tiktok import PostCapReached, PostOptions, RateLimited, TikTokClient, TokenExpired
from app.tiktok.tokens import SCOPE_FAKE_SHOP, SCOPE_PUBLISH, SCOPE_UPLOAD, TokenStore

from . import outbox, settings, slots

LEVELS = ("L0", "L1", "L2", "L3")
LEVEL_NAMES = {"L0": "手动", "L1": "草稿箱", "L2": "公开直发", "L3": "带货直发"}

MAX_ATTEMPTS = 3
RETRY_DELAYS = (timedelta(minutes=5), timedelta(minutes=30))  # 第 1、2 次失败后各等多久
RATE_LIMIT_DELAY = timedelta(minutes=2)
POST_CAP_DELAY = timedelta(hours=2)
POLL_EVERY = timedelta(seconds=30)
POLL_AFTER_ERROR = timedelta(minutes=5)
PROCESSING_TIMEOUT = timedelta(minutes=30)  # 推上去这么久平台还没处理完，算失败
INBOX_POLL_EVERY = timedelta(minutes=10)  # 到了收件箱之后，隔一阵看一眼使用者发了没有
INBOX_WATCH = timedelta(hours=48)  # 看这么久；之后只能靠使用者点“已在 App 里发布”
LEASE = timedelta(minutes=10)  # 排了后台任务之后，这么久之内不重复排


class PublishError(Exception):
    """操作不能做。消息面向使用者。"""


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _when(details: dict[str, Any], key: str) -> datetime | None:
    value = details.get(key)
    return datetime.fromisoformat(value) if value else None


def _update(job: PublishJob, **changes: Any) -> None:
    """改 details 要整个换成新字典，数据库才知道它变了。"""
    job.details = {**(job.details or {}), **changes}


def _touch(session: Session, job: PublishJob, now: datetime) -> None:
    job.updated_at = now
    session.add(job)
    session.commit()


# ── 账号和级别 ──


def account_levels(config: AppConfig) -> dict[str, str]:
    return {account.name: account.level for account in settings.current(config).accounts}


def max_level(config: AppConfig, account: str | None) -> str:
    """这个账号现在最高能用到哪一级：取决于它有没有连接 TikTok、授权里有哪些权限。"""
    if not account:
        return "L0"
    tokens = TokenStore(config.data_dir).get(account)
    fake_adapter = config.settings.adapters.tiktok == "fake"
    if tokens is None or tokens.fake != fake_adapter or tokens.refresh_expired():
        return "L0"  # 没连接；或者连接是另一种客户端留下的（假授权对真接口没用，反过来也一样）
    scopes = tokens.scopes
    if SCOPE_FAKE_SHOP in scopes and fake_adapter:
        return "L3"  # 真的带货直发还没接，只有假客户端能演示
    if SCOPE_PUBLISH in scopes:
        return "L2"
    if SCOPE_UPLOAD in scopes:
        return "L1"
    return "L0"


def level_for(config: AppConfig, account: str | None) -> str:
    """这个账号发布时用哪一级：设置页里给它定的级别，但不超过它现在能用的最高级别。"""
    wanted = account_levels(config).get(account or "", "L0")
    return min(wanted, max_level(config, account), key=LEVELS.index)


# ── 生成、排期 ──


def describe(session: Session, config: AppConfig, job: PublishJob) -> dict[str, Any]:
    """发布内容：从成片出片时存下的文案和质检结果里取。"""
    render = session.get(Render, job.render_id)
    project = session.get(Project, render.project_id) if render else None
    if render is None or project is None:
        raise PublishError("这条发布任务对应的成片不存在了")
    directory = remake_store.project_dir(config, project.id)
    copy_doc = remake_store.load_copy(directory, render.path.removesuffix(".mp4") + ".copy.json")
    return {
        "title": copy_doc.title if copy_doc else "",
        "hashtags": list(copy_doc.hashtags) if copy_doc else [],
        "product_name": project.product_name,
        "is_aigc": bool((render.qc_report or {}).get("ai_used")),
        "project_id": project.id,
        "render_version": render.version,
        "video": str(Path("projects") / remake_store.project_code(project.id) / render.path),
    }


def taken_slots(session: Session, account: str | None, exclude_id: int | None = None) -> set[datetime]:
    """这个账号已经被占掉的发布时刻。失败的不占。"""
    query = select(PublishJob).where(PublishJob.status != PUBLISH_FAILED, PublishJob.scheduled_at.is_not(None))
    return {
        job.scheduled_at
        for job in session.exec(query)
        if job.account == account and job.id != exclude_id
    }


def schedule(session: Session, config: AppConfig, job: PublishJob, now: datetime, *, after_day=None) -> None:
    """给这条任务排一个发布时刻：这个账号 now 之后最早的空位。每日上限是 0 时排不了。"""
    slot = slots.next_free_slot(
        taken_slots(session, job.account, job.id), now, settings.current(config), after_day=after_day
    )
    if slot is None:
        raise PublishError("每日上限是 0，排不了期。请在设置页把每日上限调大")
    job.scheduled_at = slot


def prepare(session: Session, config: AppConfig, job: PublishJob, now: datetime | None = None) -> PublishJob:
    """新生成的任务：补上发布内容；只有一个账号时直接给它；排一个发布时刻。已经准备过的不动。"""
    now = now or utcnow()
    if job.status != PUBLISH_PENDING:
        return job
    if not (job.details or {}).get("video"):
        _update(job, **describe(session, config, job))
    if job.account is None and job.confirmed_at is None:
        names = list(account_levels(config))
        if len(names) == 1:
            job.account = names[0]
    if job.confirmed_at is None:
        job.level = level_for(config, job.account)
    if job.scheduled_at is None:
        try:
            schedule(session, config, job, now)
        except PublishError as exc:
            _update(job, note=str(exc))
    _touch(session, job, now)
    return job


def prepare_all(session: Session, config: AppConfig, now: datetime | None = None) -> None:
    for job in session.exec(select(PublishJob).where(PublishJob.status == PUBLISH_PENDING)).all():
        if job.scheduled_at is None or not (job.details or {}).get("video"):
            try:
                prepare(session, config, job, now)
            except PublishError as exc:
                job.status, job.error = PUBLISH_FAILED, str(exc)
                _touch(session, job, now or utcnow())


def assign_account(session: Session, config: AppConfig, job: PublishJob, account: str, now: datetime) -> None:
    """换账号（空字符串表示不指定）。级别跟着账号走，发布时刻重排。确认过的要先撤回确认。"""
    if job.status != PUBLISH_PENDING or job.confirmed_at is not None:
        raise PublishError("已经确认或已经发出的任务不能换账号；要换请先撤回确认")
    account = account.strip()
    if account and account not in account_levels(config):
        raise PublishError(f"设置里没有账号 {account}")
    job.account = account or None
    job.level = level_for(config, job.account)
    job.scheduled_at = None
    schedule(session, config, job, now)
    _touch(session, job, now)


# ── 确认、撤回、手动标记 ──


def confirm(
    session: Session,
    config: AppConfig,
    job: PublishJob,
    now: datetime,
    *,
    options: PostOptions | None = None,
    title: str | None = None,
    product_id: str = "",
    send_now: bool = False,
) -> None:
    """使用者确认这一条可以发。L0 当场把材料写到 outbox；其余级别到排的时刻由 worker 发。"""
    if job.status != PUBLISH_PENDING:
        raise PublishError("这一条已经处理过了")
    if job.confirmed_at is not None:
        raise PublishError("这一条已经确认过了")
    details = job.details or {}
    if not details.get("video"):
        raise PublishError("这一条还没准备好，刷新页面后再试")
    job.level = level_for(config, job.account)
    if job.level == "L2" and options is None:
        raise PublishError("公开直发要先在确认页上选可见范围")
    if job.level == "L3" and not product_id.strip():
        raise PublishError("带货直发要填要挂的商品编号")
    if job.scheduled_at is None:
        schedule(session, config, job, now)
    if title is not None:
        _update(job, title=title.strip())
    if options is not None:
        _update(job, options=options.model_dump())
    if product_id.strip():
        _update(job, product_id=product_id.strip())

    job.confirmed_at = now
    job.error = None
    if job.level == "L0":
        details = job.details or {}
        relative = outbox.write_package(
            config,
            name=f"{remake_store.project_code(details['project_id'])}-v{details['render_version']}",
            video=config.data_dir / details["video"],
            title=details.get("title", ""),
            hashtags=details.get("hashtags", []),
            product_name=details.get("product_name", ""),
            is_aigc=bool(details.get("is_aigc")),
            account=job.account,
            scheduled_at=job.scheduled_at,
        )
        job.status = PUBLISH_PUSHED
        _update(job, outbox=relative, pushed_at=_iso(now), note="材料已写到 outbox，等你手动发布")
    else:
        if send_now:
            job.scheduled_at = now  # 不等排的时刻；每日上限在推送时照样会查
        _update(job, attempts=0, next_try_at=None, note="已确认，到点自动发")
    _touch(session, job, now)


def unconfirm(session: Session, job: PublishJob, now: datetime) -> None:
    """撤回确认：只有还没往外发的才行。"""
    if job.status != PUBLISH_PENDING or job.confirmed_at is None:
        raise PublishError("只有已确认、还没发出的任务可以撤回")
    job.confirmed_at = None
    _update(job, note="已撤回确认", next_try_at=None)
    _touch(session, job, now)


def mark_published(session: Session, job: PublishJob, now: datetime) -> None:
    """使用者说这一条他已经在 App 里发了（L0 手动发的，或 L1 从收件箱发的）。"""
    if job.status != PUBLISH_PUSHED or job.level not in ("L0", "L1"):
        raise PublishError("只有已推送的手动或草稿箱任务可以这样标记")
    if job.level == "L1" and (job.details or {}).get("remote_status") != "inbox":
        raise PublishError("平台还没把它送到收件箱，等一下再标记")
    job.status = PUBLISH_PUBLISHED
    _update(job, published_at=_iso(now), next_poll_at=None, note="你标记为已发布")
    _touch(session, job, now)


def retry(session: Session, config: AppConfig, job: PublishJob, now: datetime) -> None:
    """失败的任务手动重试：回到待发布，尽快再发一次。确认仍然有效（内容没变）。"""
    if job.status != PUBLISH_FAILED:
        raise PublishError("只有失败的任务可以重试")
    job.status = PUBLISH_PENDING
    job.error = None
    job.remote_id = None
    job.scheduled_at = now if job.confirmed_at is not None else None
    _update(job, attempts=0, next_try_at=None, remote_status=None, next_poll_at=None, note="已重新排上")
    if job.scheduled_at is None:
        schedule(session, config, job, now)
    _touch(session, job, now)


# ── 推送与轮询（由 worker 调用）──


def pushed_today(session: Session, account: str | None, day: str, exclude_id: int | None) -> int:
    """这个账号在这一天（洛杉矶日期）已经推出去几条。"""
    query = select(PublishJob).where(PublishJob.status.in_((PUBLISH_PUSHED, PUBLISH_PUBLISHED)))
    return sum(
        1
        for other in session.exec(query)
        if other.account == account and other.id != exclude_id and (other.details or {}).get("pushed_day") == day
    )


def push(session: Session, config: AppConfig, job: PublishJob, tiktok: TikTokClient, now: datetime) -> str:
    """把一条已确认、到点的任务发出去。返回这次的结果：pushed / postponed / retry / failed / skipped。"""
    if job.status != PUBLISH_PENDING or job.confirmed_at is None or job.level == "L0" or not job.account:
        return "skipped"
    if job.scheduled_at is None or job.scheduled_at > now:
        return "skipped"
    publish = settings.current(config)
    details = job.details or {}
    today = slots.local_day(now)

    # 每日上限：排期时已经保证过一次，这里发之前再查一遍（上限可能被调小，或者有任务是“现在就发”的）
    if pushed_today(session, job.account, today.isoformat(), job.id) >= publish.daily_limit:
        try:
            schedule(session, config, job, now, after_day=today)
        except PublishError as exc:
            job.status, job.error = PUBLISH_FAILED, str(exc)
            _touch(session, job, now)
            return "failed"
        _update(job, next_try_at=None, note=f"账号 {job.account} 今天已经发了 {publish.daily_limit} 条，顺延到下一个空位")
        _touch(session, job, now)
        return "postponed"

    attempts = int(details.get("attempts") or 0) + 1
    video = config.data_dir / details["video"]
    caption = outbox.caption_text(details.get("title", ""), details.get("hashtags", []))
    try:
        if job.level == "L1":
            result = tiktok.upload_to_inbox(job.account, video)
        elif job.level == "L2":
            result = tiktok.direct_post(
                job.account, video, title=caption, options=PostOptions(**details["options"])
            )
        else:
            result = tiktok.post_shoppable(
                job.account, video, title=caption, product_id=details["product_id"], is_aigc=bool(details.get("is_aigc"))
            )
    except RateLimited as exc:
        _update(job, next_try_at=_iso(now + RATE_LIMIT_DELAY), note=str(exc))
        job.error = str(exc)
        _touch(session, job, now)
        return "postponed"
    except PostCapReached as exc:
        _update(job, next_try_at=_iso(now + POST_CAP_DELAY), note=str(exc))
        job.error = str(exc)
        _touch(session, job, now)
        return "postponed"
    except TokenExpired as exc:
        # 客户端已经试过刷新令牌了，再试也没用：要使用者重新连接账号
        job.status, job.error = PUBLISH_FAILED, str(exc)
        _update(job, attempts=attempts, note="需要重新连接账号后再重试")
        _touch(session, job, now)
        return "failed"
    except Exception as exc:  # 接口报错、网络问题、还没接的级别：都按一次失败算
        job.error = str(exc) or type(exc).__name__
        if attempts >= MAX_ATTEMPTS:
            job.status = PUBLISH_FAILED
            _update(job, attempts=attempts, next_try_at=None, note=f"试了 {attempts} 次都没成功")
            _touch(session, job, now)
            return "failed"
        delay = RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1]
        _update(job, attempts=attempts, next_try_at=_iso(now + delay), note=f"第 {attempts} 次没成功，稍后自动再试")
        _touch(session, job, now)
        return "retry"

    job.status = PUBLISH_PUSHED
    job.remote_id = result.remote_id
    job.error = None
    _update(
        job,
        attempts=attempts,
        next_try_at=None,
        remote_status="processing",
        pushed_at=_iso(now),
        pushed_day=today.isoformat(),
        next_poll_at=_iso(now + POLL_EVERY),
        note="已交给平台，正在处理",
    )
    _touch(session, job, now)
    return "pushed"


def poll(session: Session, config: AppConfig, job: PublishJob, tiktok: TikTokClient, now: datetime) -> str:
    """查一次平台那边的结果，回写状态。返回查到的状态。"""
    if job.status != PUBLISH_PUSHED or job.level == "L0" or not job.remote_id:
        return "skipped"
    details = job.details or {}
    pushed_at = _when(details, "pushed_at") or now
    try:
        result = tiktok.get_publish_status(job.account, job.remote_id)
    except Exception as exc:  # 查不到不改变任务的状态，过一阵再查
        _update(job, next_poll_at=_iso(now + POLL_AFTER_ERROR), note=f"查询发布结果没成功：{exc}")
        _touch(session, job, now)
        return "error"

    if result.status == "published":
        job.status = PUBLISH_PUBLISHED
        _update(job, remote_status="published", published_at=_iso(now), next_poll_at=None, note=result.detail or "已发布")
    elif result.status == "failed":
        job.status = PUBLISH_FAILED
        job.error = f"平台处理失败：{result.detail or '没有给原因'}"
        _update(job, remote_status="failed", next_poll_at=None, note="平台处理失败")
    elif result.status == "inbox":
        watching = now - pushed_at < INBOX_WATCH
        _update(
            job,
            remote_status="inbox",
            next_poll_at=_iso(now + INBOX_POLL_EVERY) if watching else None,
            note="已到账号收件箱，等你在 App 里发布",
        )
    elif now - pushed_at > PROCESSING_TIMEOUT:
        job.status = PUBLISH_FAILED
        job.error = "平台处理超时：推上去半小时了还没有结果"
        _update(job, next_poll_at=None, note="平台处理超时")
    else:
        _update(job, remote_status="processing", next_poll_at=_iso(now + POLL_EVERY), note="平台正在处理")
    _touch(session, job, now)
    return result.status


def tick(engine: Engine, config: AppConfig, now: datetime | None = None) -> dict[str, int]:
    """定时调用：给新任务排期，把到点该推送的、该查结果的排成后台任务。"""
    now = now or utcnow()
    counts = {"push": 0, "poll": 0}
    with Session(engine) as session:
        prepare_all(session, config, now)
        for job in session.exec(select(PublishJob).where(PublishJob.status.in_((PUBLISH_PENDING, PUBLISH_PUSHED)))).all():
            details = job.details or {}
            if job.level == "L0":
                continue
            if job.status == PUBLISH_PENDING:
                next_try = _when(details, "next_try_at")
                due = (
                    job.confirmed_at is not None
                    and job.scheduled_at is not None
                    and job.scheduled_at <= now
                    and (next_try is None or next_try <= now)
                )
                if due:
                    _update(job, next_try_at=_iso(now + LEASE))
                    _touch(session, job, now)
                    jobs.enqueue(session, "publish_push", {"publish_job_id": job.id})
                    counts["push"] += 1
            else:
                next_poll = _when(details, "next_poll_at")
                if next_poll is not None and next_poll <= now:
                    _update(job, next_poll_at=_iso(now + LEASE))
                    _touch(session, job, now)
                    jobs.enqueue(session, "publish_poll", {"publish_job_id": job.id})
                    counts["poll"] += 1
    return counts
