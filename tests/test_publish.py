"""M4 发布队列：排期、L0 的 outbox、确认后才发、推送与轮询、限流、令牌过期、每日上限、重试、设置的保存。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from sqlmodel import Session, select

from app.config import ConfigError, PublishAccount, load_config
from app.db.models import Job, Project, PublishJob, Render, Storyboard, Video
from app.publish import jobs as publish_jobs
from app.publish import service, settings, slots
from app.remake import store as remake_store
from app.remake.schema import CopyDoc
from app.tiktok import PostCapReached, PostOptions, RateLimited, TikTokError, TokenExpired
from app.tiktok.fake import FakeTikTok
from app.tiktok.tokens import TokenSet, TokenStore
from app.worker import run_once

LA = ZoneInfo("America/Los_Angeles")


def la(month, day, hour, minute=0) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=LA).astimezone(timezone.utc)


NOON = la(11, 28, 12)  # 洛杉矶 11-28 中午：当天的发布时刻（18:00、20:00）还没到


def set_accounts(root, accounts: list[tuple[str, str]], daily_limit: int | None = None):
    """改测试用的 settings.yaml，返回重新读出来的配置。"""
    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["publish"]["accounts"] = [{"name": name, "level": level} for name, level in accounts]
    if daily_limit is not None:
        data["publish"]["daily_limit"] = daily_limit
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return load_config(root=root)


def connect(config, account: str, scope: str, fake: bool = True) -> None:
    now = datetime.now(timezone.utc)
    TokenStore(config.data_dir).put(
        account,
        TokenSet(access_token="a", refresh_token="r", scope=scope, fake=fake,
                 expires_at=now + timedelta(hours=2), refresh_expires_at=now + timedelta(days=180)),
    )  # fmt: skip


def approved_render(session, config, *, ai: bool = False, title="My picky cat finally drinks") -> PublishJob:
    """一条审过的成片，以及通过时生成的那条发布任务（和翻拍工作台生成的一样）。"""
    video = Video(caption="reference")
    session.add(video)
    session.commit()
    storyboard = Storyboard(video_id=video.id, json_path="x.json")
    session.add(storyboard)
    session.commit()
    project = Project(storyboard_id=storyboard.id, product_name="Cat Fountain", selling_points=["a", "b", "c"])
    session.add(project)
    session.commit()
    directory = remake_store.project_dir(config, project.id)
    remake_store.ensure_dirs(directory)
    (directory / "renders/render_v1.mp4").write_bytes(b"not really a video" * 10)
    remake_store.save_copy(
        directory,
        CopyDoc(storyboard="v_0001@1", title=title, hashtags=["catsoftiktok", "petfountain"]),
        "renders/render_v1.copy.json",
    )
    render = Render(project_id=project.id, version=1, path="renders/render_v1.mp4", qc_report={"ai_used": ai}, approved=True)
    session.add(render)
    session.commit()
    job = PublishJob(render_id=render.id, level="L0")
    session.add(job)
    session.commit()
    session.refresh(job)
    return job


# ── 排期 ──


def test_day_slots_are_spread_inside_the_window_in_la_time(config):
    publish = settings.current(config)  # 每天 2 条，17:00–21:00
    winter = [s.astimezone(LA).strftime("%m-%d %H:%M %z") for s in slots.day_slots(date(2026, 11, 28), publish)]
    assert winter == ["11-28 18:00 -0800", "11-28 20:00 -0800"]
    summer = slots.day_slots(date(2026, 7, 1), publish)
    assert [s.astimezone(timezone.utc).strftime("%m-%d %H:%M") for s in summer] == ["07-02 01:00", "07-02 03:00"]

    three = publish.model_copy(update={"daily_limit": 3})
    assert [s.astimezone(LA).strftime("%H:%M") for s in slots.day_slots(date(2026, 11, 28), three)] == ["17:40", "19:00", "20:20"]
    assert slots.day_slots(date(2026, 11, 28), publish.model_copy(update={"daily_limit": 0})) == []


def test_next_free_slot_skips_past_and_taken_ones(config):
    publish = settings.current(config)
    first, second = slots.day_slots(date(2026, 11, 28), publish)
    tomorrow = slots.day_slots(date(2026, 11, 29), publish)

    assert slots.next_free_slot(set(), NOON, publish) == first
    assert slots.next_free_slot({first}, NOON, publish) == second
    assert slots.next_free_slot({first, second}, NOON, publish) == tomorrow[0]  # 今天排满了，排到明天
    assert slots.next_free_slot(set(), la(11, 28, 18), publish) == second  # 正好到点的那个算过去了
    assert slots.next_free_slot(set(), la(11, 28, 20, 1), publish) == tomorrow[0]
    assert slots.next_free_slot(set(), NOON, publish, after_day=date(2026, 11, 28)) == tomorrow[0]
    assert slots.next_free_slot(set(), NOON, publish.model_copy(update={"daily_limit": 0})) is None


def test_jobs_get_consecutive_slots_and_never_more_than_the_daily_limit(config, engine):
    with Session(engine) as session:
        made = [service.prepare(session, config, approved_render(session, config), NOON) for _ in range(5)]
        times = [job.scheduled_at.astimezone(LA).strftime("%m-%d %H:%M") for job in made]
    assert times == ["11-28 18:00", "11-28 20:00", "11-29 18:00", "11-29 20:00", "11-30 18:00"]


# ── 准备：内容从成片里取 ──


def test_prepare_fills_content_from_the_render(config, engine):
    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config, ai=True), NOON)
        assert job.status == "pending" and job.confirmed_at is None and (job.account, job.level) == (None, "L0")
        assert job.details["title"] == "My picky cat finally drinks"
        assert job.details["hashtags"] == ["catsoftiktok", "petfountain"]
        assert (job.details["product_name"], job.details["is_aigc"]) == ("Cat Fountain", True)
        assert job.details["video"] == "projects/p_0001/renders/render_v1.mp4"
        first = job.scheduled_at
        assert service.prepare(session, config, job, NOON + timedelta(days=3)).scheduled_at == first  # 准备过的不动


# ── L0 ──


def test_l0_confirm_writes_the_outbox_and_waits_for_manual_done(config, engine):
    config.ensure_dirs()
    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config, ai=True), NOON)
        assert not any((config.data_dir / "outbox").iterdir())  # 没确认之前什么都不写
        service.confirm(session, config, job, NOON)

        assert job.status == "pushed" and job.confirmed_at == NOON
        folder = config.data_dir / job.details["outbox"]
        assert job.details["outbox"] == "outbox/2026-11-28/p_0001-v1"
        assert (folder / "video.mp4").read_bytes() == b"not really a video" * 10
        assert (folder / "caption.txt").read_text(encoding="utf-8") == "My picky cat finally drinks #catsoftiktok #petfountain\n"
        notes = (folder / "发布说明.md").read_text(encoding="utf-8")
        for text in ("建议发布时间：2026-11-28 18:00（洛杉矶时间）", "要挂的商品：Cat Fountain", "AI 标注：要打开", "打开“AI 生成内容”标注"):
            assert text in notes

        with pytest.raises(service.PublishError):
            service.confirm(session, config, job, NOON)
        service.mark_published(session, job, NOON + timedelta(hours=7))
        assert job.status == "published" and job.details["published_at"]
        with pytest.raises(service.PublishError):
            service.mark_published(session, job, NOON)

    # L0 完全不碰 TikTok 接口，也不产生后台任务
    assert service.tick(engine, config, NOON + timedelta(days=1)) == {"push": 0, "poll": 0}


# ── 账号与级别 ──


def test_level_follows_the_account_setting_but_never_exceeds_what_is_connected(root, engine):
    config = set_accounts(root, [("shop", "L2"), ("backup", "L1"), ("plain", "L0")])
    assert service.max_level(config, None) == "L0" and service.level_for(config, "shop") == "L0"  # 没连接

    connect(config, "shop", "user.info.basic,video.upload")
    assert (service.max_level(config, "shop"), service.level_for(config, "shop")) == ("L1", "L1")  # 想要 L2，只授权到 L1
    connect(config, "shop", "user.info.basic,video.upload,video.publish")
    assert service.level_for(config, "shop") == "L2"
    connect(config, "backup", "video.upload,video.publish,fake.shop")
    assert (service.max_level(config, "backup"), service.level_for(config, "backup")) == ("L3", "L1")
    connect(config, "plain", "video.upload", fake=False)  # 真授权在假客户端下不算数，反过来也一样
    assert service.max_level(config, "plain") == "L0"

    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config), NOON)
        assert job.account is None  # 账号不止一个，不替使用者选
        service.assign_account(session, config, job, "shop", NOON)
        assert (job.account, job.level) == ("shop", "L2")
        with pytest.raises(service.PublishError, match="没有账号"):
            service.assign_account(session, config, job, "nobody", NOON)


def test_single_account_is_assigned_automatically(root, engine):
    config = set_accounts(root, [("shop", "L1")])
    connect(config, "shop", "video.upload")
    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config), NOON)
        assert (job.account, job.level) == ("shop", "L1")


# ── L1：确认后到点才发 ──


@pytest.fixture
def l1(root, engine):
    config = set_accounts(root, [("shop", "L1")])
    connect(config, "shop", "video.upload")
    with Session(engine) as session:
        job_id = service.prepare(session, config, approved_render(session, config), NOON).id
    return config, job_id


def get(engine, job_id: int) -> PublishJob:
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        _ = job.details, job.scheduled_at
        return job


def test_nothing_is_sent_without_confirmation(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    late = la(11, 29, 23)  # 排的时刻早过了
    assert service.tick(engine, config, late) == {"push": 0, "poll": 0}
    with Session(engine) as session:
        assert service.push(session, config, session.get(PublishJob, job_id), tiktok, late) == "skipped"
    assert tiktok.posts == {} and get(engine, job_id).status == "pending"


def test_l1_success_goes_pending_pushed_inbox_published(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    with Session(engine) as session:
        service.confirm(session, config, session.get(PublishJob, job_id), NOON)
    slot = get(engine, job_id).scheduled_at
    assert slot == la(11, 28, 18)

    assert service.tick(engine, config, slot - timedelta(minutes=1)) == {"push": 0, "poll": 0}  # 还没到点
    assert tiktok.posts == {}
    assert service.tick(engine, config, slot) == {"push": 1, "poll": 0}
    assert service.tick(engine, config, slot + timedelta(seconds=30)) == {"push": 0, "poll": 0}  # 不重复排
    with Session(engine) as session:
        assert service.push(session, config, session.get(PublishJob, job_id), tiktok, slot) == "pushed"
    job = get(engine, job_id)
    assert (job.status, job.remote_id, job.details["remote_status"]) == ("pushed", "fake-inbox-1", "processing")
    assert job.details["pushed_day"] == "2026-11-28" and job.details["attempts"] == 1
    (post,) = tiktok.posts.values()
    assert post["account"] == "shop" and post["video_path"].endswith("projects/p_0001/renders/render_v1.mp4")

    with Session(engine) as session:  # 还在处理时不能标记已发布
        with pytest.raises(service.PublishError, match="还没把它送到收件箱"):
            service.mark_published(session, session.get(PublishJob, job_id), slot)
    assert service.tick(engine, config, slot + timedelta(seconds=40)) == {"push": 0, "poll": 1}
    with Session(engine) as session:
        assert service.poll(session, config, session.get(PublishJob, job_id), tiktok, slot + timedelta(seconds=40)) == "inbox"
    job = get(engine, job_id)
    assert job.status == "pushed" and job.details["remote_status"] == "inbox" and "收件箱" in job.details["note"]
    assert job.details["next_poll_at"]  # 之后隔一阵看一眼使用者发了没有

    with Session(engine) as session:
        service.mark_published(session, session.get(PublishJob, job_id), slot + timedelta(hours=1))
    assert get(engine, job_id).status == "published"
    assert service.tick(engine, config, slot + timedelta(days=1)) == {"push": 0, "poll": 0}


def test_inbox_post_detected_by_polling_and_watch_window_ends(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON, send_now=True)
        assert job.scheduled_at == NOON
        service.push(session, config, job, tiktok, NOON)
        service.poll(session, config, job, tiktok, NOON + timedelta(minutes=1))

        # 48 小时后还在收件箱：不再轮询，只能等使用者自己标记
        service.poll(session, config, job, tiktok, NOON + timedelta(hours=49))
        assert job.status == "pushed" and job.details["next_poll_at"] is None

        tiktok.posts[job.remote_id]["final"] = "published"  # 使用者在 App 里发了
        assert service.poll(session, config, job, tiktok, NOON + timedelta(hours=50)) == "published"
        assert job.status == "published"


def test_unconfirm_takes_it_back_before_sending(l1, engine):
    config, job_id = l1
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON)
        with pytest.raises(service.PublishError, match="先撤回确认"):
            service.assign_account(session, config, job, "", NOON)
        service.unconfirm(session, job, NOON)
        assert job.confirmed_at is None and job.status == "pending"
    assert service.tick(engine, config, la(11, 28, 19)) == {"push": 0, "poll": 0}


# ── 限流、令牌过期、接口报错 ──


def test_rate_limit_only_postpones(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    slot = la(11, 28, 18)
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON)
        tiktok.fail_next = RateLimited("TikTok 接口限流了，稍后会自动再试")
        assert service.push(session, config, job, tiktok, slot) == "postponed"
        assert job.status == "pending" and "限流" in job.error and job.details["attempts"] == 0  # 不算一次失败
    assert service.tick(engine, config, slot + timedelta(minutes=1)) == {"push": 0, "poll": 0}
    assert service.tick(engine, config, slot + timedelta(minutes=2)) == {"push": 1, "poll": 0}
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        assert service.push(session, config, job, tiktok, slot + timedelta(minutes=2)) == "pushed"
        assert job.error is None

        other = service.prepare(session, config, approved_render(session, config), NOON)
        service.confirm(session, config, other, NOON, send_now=True)
        tiktok.fail_next = PostCapReached("平台对这个账号的发布数量上限到了")
        assert service.push(session, config, other, tiktok, slot + timedelta(minutes=3)) == "postponed"
        assert other.details["next_try_at"] == (slot + timedelta(minutes=3) + service.POST_CAP_DELAY).isoformat()


def test_expired_token_fails_at_once_and_can_be_retried_after_reconnecting(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    slot = la(11, 28, 18)
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON)
        tiktok.fail_next = TokenExpired("账号 shop 的授权过期了，请在设置页重新连接")
        assert service.push(session, config, job, tiktok, slot) == "failed"
        assert job.status == "failed" and "重新连接" in job.error
    assert service.tick(engine, config, slot + timedelta(hours=5)) == {"push": 0, "poll": 0}  # 失败的不会自己再发

    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        later = slot + timedelta(hours=6)
        service.retry(session, config, job, later)
        assert (job.status, job.error, job.scheduled_at) == ("pending", None, later) and job.confirmed_at == NOON
        assert service.push(session, config, job, tiktok, later) == "pushed"
        with pytest.raises(service.PublishError):
            service.retry(session, config, job, later)


def test_api_errors_are_retried_then_marked_failed(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    now = la(11, 28, 18)
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON)
        outcomes = []
        for _ in range(3):
            tiktok.fail_next = TikTokError("上传视频第 1/1 片失败（HTTP 500）")
            outcomes.append(service.push(session, config, job, tiktok, now))
            next_try = job.details.get("next_try_at")
            if next_try:
                assert service.tick(engine, config, now + timedelta(minutes=1)) == {"push": 0, "poll": 0}  # 还没到再试的时候
                now = datetime.fromisoformat(next_try)
        assert outcomes == ["retry", "retry", "failed"]
        session.refresh(job)
        assert job.status == "failed" and "HTTP 500" in job.error and job.details["attempts"] == 3
        assert "试了 3 次" in job.details["note"]
    assert tiktok.posts == {}


def test_platform_failure_and_processing_timeout(l1, engine):
    config, job_id = l1
    tiktok = FakeTikTok()
    with Session(engine) as session:
        job = session.get(PublishJob, job_id)
        service.confirm(session, config, job, NOON, send_now=True)
        service.push(session, config, job, tiktok, NOON)
        tiktok.fail_next = RateLimited("限流")  # 查结果时出错：状态不变，过一阵再查
        assert service.poll(session, config, job, tiktok, NOON + timedelta(minutes=1)) == "error"
        assert job.status == "pushed" and "查询发布结果没成功" in job.details["note"]

        tiktok.posts[job.remote_id]["final"] = "processing"
        assert service.poll(session, config, job, tiktok, NOON + timedelta(minutes=10)) == "processing"
        assert job.status == "pushed"
        service.poll(session, config, job, tiktok, NOON + timedelta(minutes=31))
        assert job.status == "failed" and "超时" in job.error

        other = service.prepare(session, config, approved_render(session, config), NOON)
        service.confirm(session, config, other, NOON, send_now=True)
        service.push(session, config, other, tiktok, NOON + timedelta(hours=1))
        tiktok.posts.pop(other.remote_id)
        other.remote_id = "gone"
        assert service.poll(session, config, other, tiktok, NOON + timedelta(hours=1, minutes=1)) == "failed"
        assert other.status == "failed" and "平台处理失败" in other.error


# ── 每日上限 ──


def test_over_the_daily_limit_is_pushed_to_the_next_day(root, engine):
    config = set_accounts(root, [("shop", "L1")])
    connect(config, "shop", "video.upload")
    tiktok = FakeTikTok()
    evening = la(11, 28, 19)
    with Session(engine) as session:
        made = [service.prepare(session, config, approved_render(session, config), NOON) for _ in range(3)]
        for job in made:  # 三条都要求“现在就发”，绕过了排期
            service.confirm(session, config, job, NOON, send_now=True)
        outcomes = [service.push(session, config, job, tiktok, evening) for job in made]
        assert outcomes == ["pushed", "pushed", "postponed"]  # 每天 2 条
        third = made[2]
        assert third.status == "pending" and third.scheduled_at == la(11, 29, 18) and "今天已经发了 2 条" in third.details["note"]
        assert len(tiktok.posts) == 2
        assert service.push(session, config, third, tiktok, evening + timedelta(hours=1)) == "skipped"  # 还没到新的时刻
        assert service.push(session, config, third, tiktok, la(11, 29, 18)) == "pushed"  # 第二天照常发

        # 另一个账号有自己的额度
        assert service.pushed_today(session, "other", "2026-11-28", None) == 0


# ── L2、L3 ──


def test_l2_needs_the_users_choices_and_passes_them_on(root, engine):
    config = set_accounts(root, [("shop", "L2")])
    connect(config, "shop", "video.upload,video.publish")
    tiktok = FakeTikTok()
    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config, ai=True), NOON)
        assert job.level == "L2"
        with pytest.raises(service.PublishError, match="先在确认页上选可见范围"):
            service.confirm(session, config, job, NOON)
        options = PostOptions(privacy_level="SELF_ONLY", allow_comment=True, brand_organic=True, is_aigc=True)
        service.confirm(session, config, job, NOON, options=options, title="Edited title", send_now=True)
        assert service.push(session, config, job, tiktok, NOON) == "pushed"
        (post,) = tiktok.posts.values()
        assert post["title"] == "Edited title #catsoftiktok #petfountain"
        assert (post["privacy_level"], post["allow_comment"], post["brand_organic"], post["is_aigc"]) == ("SELF_ONLY", True, True, True)
        assert service.poll(session, config, job, tiktok, NOON + timedelta(minutes=1)) == "published"
        assert job.status == "published"
        with pytest.raises(service.PublishError):  # 直发的不能手动标记
            service.mark_published(session, job, NOON)


def test_l3_needs_a_product_id(root, engine):
    config = set_accounts(root, [("shop", "L3")])
    connect(config, "shop", "video.upload,video.publish,fake.shop")
    tiktok = FakeTikTok()
    with Session(engine) as session:
        job = service.prepare(session, config, approved_render(session, config), NOON)
        with pytest.raises(service.PublishError, match="商品编号"):
            service.confirm(session, config, job, NOON)
        service.confirm(session, config, job, NOON, product_id=" 1729384756 ", send_now=True)
        service.push(session, config, job, tiktok, NOON)
        (post,) = tiktok.posts.values()
        assert (post["product_id"], post["is_aigc"]) == ("1729384756", False)


# ── 通过 worker 跑 ──


def test_push_and_poll_run_as_worker_jobs(l1, engine, monkeypatch):
    config, job_id = l1
    tiktok = FakeTikTok()
    monkeypatch.setattr(publish_jobs, "get_tiktok", lambda config: tiktok)
    monkeypatch.setattr(service, "utcnow", lambda: la(11, 28, 18, 5))
    monkeypatch.setattr(publish_jobs, "utcnow", lambda: la(11, 28, 18, 5))
    with Session(engine) as session:
        service.confirm(session, config, session.get(PublishJob, job_id), NOON)

    assert service.tick(engine, config) == {"push": 1, "poll": 0}
    assert run_once(engine, config) is True
    assert get(engine, job_id).status == "pushed"
    monkeypatch.setattr(service, "utcnow", lambda: la(11, 28, 18, 6))
    monkeypatch.setattr(publish_jobs, "utcnow", lambda: la(11, 28, 18, 6))
    assert service.tick(engine, config) == {"push": 0, "poll": 1}
    assert run_once(engine, config) is True
    assert get(engine, job_id).details["remote_status"] == "inbox"
    with Session(engine) as session:
        results = [(job.type, job.status, job.result) for job in session.exec(select(Job))]
    assert results == [("publish_push", "done", {"outcome": "pushed"}), ("publish_poll", "done", {"outcome": "inbox"})]


def test_scheduler_gets_the_publish_tick(config, engine):
    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    publish_jobs.add_to_scheduler(scheduler, engine, config)
    (job,) = scheduler.get_jobs()
    assert job.id == "publish_tick" and job.trigger.interval == timedelta(seconds=30)


# ── 设置的保存 ──


def test_saving_publish_settings_rewrites_only_that_section(root, config):
    path = root / "config/settings.yaml"
    before = path.read_text(encoding="utf-8")
    publish = settings.current(config)
    changed = publish.model_copy(
        update={
            "daily_limit": 3,
            "window": publish.window.model_copy(update={"start": "16:30", "end": "20:00"}),
            "accounts": [PublishAccount(name="my_shop", level="L1"), PublishAccount(name="backup.acct", level="L0")],
        }
    )
    settings.save(config, changed)

    after = path.read_text(encoding="utf-8")
    assert settings.current(config) == changed
    assert load_config(root=root).settings.publish == changed  # 重启后读到的也是它
    cut = lambda text: (text.split("publish:")[0], text.split("outreach:")[1])  # noqa: E731
    assert cut(before) == cut(after)  # 其余部分和注释原样不动
    assert "- {name: my_shop, level: L1}" in after and "# 每个账号每天最多排几条" in after

    settings.save(config, changed.model_copy(update={"accounts": []}))
    assert settings.current(config).accounts == [] and cut(before) == cut(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("update", "message"),
    [
        ({"window": {"start": "21:00", "end": "17:00"}}, "结束时间要晚于开始时间"),
        ({"accounts": [{"name": "a", "level": "L0"}, {"name": "a", "level": "L1"}]}, "不能重复"),
        ({"accounts": [{"name": "has space", "level": "L0"}]}, "只能用字母"),
        ({"accounts": [{"name": "x: {evil: yaml}", "level": "L0"}]}, "只能用字母"),
    ],
)
def test_bad_publish_settings_are_refused_and_the_file_is_untouched(root, config, update, message):
    path = root / "config/settings.yaml"
    before = path.read_text(encoding="utf-8")
    publish = settings.current(config)
    data = {**publish.model_dump(), **update}
    with pytest.raises(ConfigError, match=message):
        settings.save(config, type(publish).model_validate(data))
    assert path.read_text(encoding="utf-8") == before
