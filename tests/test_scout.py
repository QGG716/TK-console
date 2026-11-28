"""M3 选片：数据源、粗筛、阈值分类、打分、跑完一轮、纠正记录、时区换算与定时、inbox 配对。"""

from __future__ import annotations

import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import yaml
from sqlmodel import Session, select

from app import jobs
from app.config import load_config
from app.db.models import JOB_DONE, LABEL_COMMERCE, LABEL_VIRAL, Job, ScoutReview, Video, VideoMetrics
from app.llm.fake import FakeLLM
from app.scout import pipeline, schedule, store
from app.scout.classify import Classification, classify, engagement_rate
from app.scout.filter import DUPLICATE, DURATION, KNOWN, LANGUAGE, TOO_OLD, coarse_filter, merge
from app.scout.score import Correction, score_video, scorecard_schema, system_prompt, user_prompt
from app.sources import VideoCandidate, get_source
from app.sources.fake import FakeSource
from app.sources.manual import ManualSource
from app.sources.urls import normalize_url, parse_video_url, profile_url
from app.worker import run_once
from tests.fixtures.make_video import make_test_video

NOW = datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc)
LA = ZoneInfo("America/Los_Angeles")


def cand(n: int = 1, **fields) -> VideoCandidate:
    base = {
        "url": f"https://www.tiktok.com/@cat{n}/video/73900000000{n:02d}",
        "author_handle": f"cat{n}",
        "caption": f"video {n}",
        "language": "en",
        "duration": 20.0,
        "posted_at": NOW - timedelta(days=1),
        "plays": 100_000,
        "likes": 1_000,
        "comments": 100,
        "shares": 100,
    }
    return VideoCandidate(**{**base, **fields})


# ── 链接 ──


def test_urls_are_normalized_and_parsed():
    url = "https://WWW.TikTok.com/@cat.mom/video/7391234567890/?is_from_webapp=1&lang=en#x"
    assert normalize_url(url) == "https://www.tiktok.com/@cat.mom/video/7391234567890"
    assert parse_video_url(url) == ("cat.mom", "7391234567890")
    assert parse_video_url("https://vm.tiktok.com/ZMabc/") == (None, None)
    assert profile_url(url, "@cat.mom") == "https://WWW.TikTok.com/@cat.mom"
    assert normalize_url("  not a url ") == "not a url"


# ── 数据源 ──


def test_fake_source_has_new_videos_every_day_and_is_repeatable():
    def urls(day):
        source = FakeSource(now=datetime(2026, 11, day, 12, tzinfo=timezone.utc))
        return {v.url for v in source.list_candidates(region="US", category="pets", days=7, ranking="plays")}

    assert urls(28) == urls(28)
    assert len(urls(29) - urls(28)) >= 5 and len(urls(30) - urls(29)) >= 5
    assert all(u.startswith("https://example.com/") for u in urls(28))


def test_manual_source_reads_candidate_tables(tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "candidates-1128.csv").write_text(
        "url,author_handle,caption,language,duration,posted_at,plays,likes,comments,shares,linked_product,units_sold,extra\n"
        'https://www.tiktok.com/@a/video/111111111/?x=1,@a,"hello, world",en,21.5,2026-11-27,"1,200,000",90000,2000,8000,Dog Harness,3400,ignored\n'
        "https://www.tiktok.com/@b/video/222222222,,no numbers,,,,,,,,,,\n"
        "https://www.tiktok.com/@old/video/333333333,old,old one,en,20,2026-11-01T00:00:00+00:00,900000,,,,,,\n"
        ",nobody,row without url,,,,,,,,,,\n",
        encoding="utf-8",
    )
    (inbox / "notes.csv").write_text("url\nhttps://www.tiktok.com/@x/video/999999999\n", encoding="utf-8")
    source = ManualSource(inbox, now=NOW)

    by_plays = source.list_candidates(region="US", category="pets", days=7, ranking="plays")
    assert [v.author_handle for v in by_plays] == ["a", "b"]  # 太旧的不要；没写发布时间的留着
    first = by_plays[0]
    assert first.url == "https://www.tiktok.com/@a/video/111111111"
    assert (first.caption, first.duration, first.plays, first.units_sold) == ("hello, world", 21.5, 1_200_000, 3400)
    assert first.posted_at == datetime(2026, 11, 27, tzinfo=timezone.utc)
    assert (by_plays[1].plays, by_plays[1].language, by_plays[1].duration) == (None, None, None)  # 没有的数据不猜
    assert [v.author_handle for v in source.list_candidates(region="US", category="pets", days=7, ranking="sales")] == ["a"]

    assert source.get_video("https://www.tiktok.com/@a/video/111111111?lang=en").plays == 1_200_000
    unknown = source.get_video("https://www.tiktok.com/@zed/video/444444444")
    assert (unknown.author_handle, unknown.plays, unknown.caption) == ("zed", None, "")
    assert source.get_video("https://vm.tiktok.com/ZMabc/") is None
    assert source.get_creator("@a").followers is None
    assert ManualSource(tmp_path / "missing").list_candidates(region="US", category="pets", days=7, ranking="plays") == []


def test_config_selects_manual_source(root):
    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"]["sources"] = "manual"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert isinstance(get_source(load_config(root=root)), ManualSource)


def test_auto_downloader_is_only_loaded_in_auto_mode(root, config):
    from app.sources import download

    sys.modules.pop("app.sources.auto_download", None)
    assert config.settings.download.mode == "manual"
    assert download.get_downloader(config) is None
    assert "app.sources.auto_download" not in sys.modules  # 默认配置下这个文件根本没被加载

    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["download"]["mode"] = "auto"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    downloader = download.get_downloader(load_config(root=root))
    assert "app.sources.auto_download" in sys.modules
    with pytest.raises(download.DownloadError, match="下载方式未定"):
        downloader.download("https://example.com/@a/video/1", root)


# ── 粗筛 ──


def test_merge_removes_duplicates_and_fills_gaps():
    a = cand(1, units_sold=None, linked_product=None, plays=500)
    b = cand(1, url=a.url + "/?from=sales", units_sold=30, linked_product="Dog Harness", plays=999)
    merged, duplicates = merge([a, b, cand(2)])
    assert duplicates == 1 and len(merged) == 2
    assert (merged[0].plays, merged[0].units_sold, merged[0].linked_product) == (500, 30, "Dog Harness")


def test_coarse_filter_keeps_english_in_range_recent_and_new(config):
    persona = config.persona
    candidates = [
        cand(1),
        cand(1),  # 两个榜单上各出现一次
        cand(2, language="es"),
        cand(3, duration=6.9),
        cand(4, duration=60.1),
        cand(5, posted_at=NOW - timedelta(days=7, minutes=1)),
        cand(6),  # 收藏过了
        cand(7, duration=7.0, posted_at=NOW - timedelta(days=7)),  # 都正好在边界上
        cand(8, duration=60.0, language="en-GB"),
        cand(9, language=None, duration=None, posted_at=None),  # 数据源没给的不当作不合格
    ]
    result = coarse_filter(candidates, persona, {cand(6).url}, NOW)

    assert [c.author_handle for c in result.kept] == ["cat1", "cat7", "cat8", "cat9"]
    assert result.dropped == {DUPLICATE: 1, LANGUAGE: 1, DURATION: 2, TOO_OLD: 1, KNOWN: 1}


# ── 阈值分类 ──


def test_engagement_rate():
    assert engagement_rate(cand(plays=1000, likes=60, comments=10, shares=10)) == pytest.approx(0.08)
    assert engagement_rate(cand(plays=0)) is None
    assert engagement_rate(cand(plays=None)) is None
    assert engagement_rate(cand(plays=1000, likes=None, comments=None, shares=None)) is None
    assert engagement_rate(cand(plays=1000, likes=50, comments=None, shares=None)) == pytest.approx(0.05)


@pytest.mark.parametrize(
    ("fields", "label", "hot"),
    [
        # 带货线：关联销量达到 1
        ({"linked_product": "Bowl", "units_sold": 1}, LABEL_COMMERCE, False),
        ({"linked_product": "Bowl", "units_sold": 0}, None, False),
        ({"linked_product": "Bowl", "units_sold": None}, None, False),  # 不知道销量，不当作达标
        ({"linked_product": None, "units_sold": 50}, None, False),  # 没挂商品
        # 爆款线：播放达到 50 万
        ({"plays": 500_000}, LABEL_VIRAL, False),
        ({"plays": 499_999}, None, False),
        # 或互动率达到 8%
        ({"plays": 10_000, "likes": 700, "comments": 50, "shares": 50}, LABEL_VIRAL, False),
        ({"plays": 10_000, "likes": 700, "comments": 50, "shares": 49}, None, False),
        # 两条都满足：带货并加“爆”
        ({"linked_product": "Bowl", "units_sold": 1, "plays": 500_000}, LABEL_COMMERCE, True),
        ({"linked_product": "Bowl", "units_sold": 9, "plays": 10_000, "likes": 800}, LABEL_COMMERCE, True),
        # 挂了商品但没卖动、播放达标：按爆款收
        ({"linked_product": "Bowl", "units_sold": 0, "plays": 900_000}, LABEL_VIRAL, False),
        # 都不满足：丢弃
        ({}, None, False),
        ({"plays": None, "likes": None, "comments": None, "shares": None}, None, False),
    ],
)
def test_classify_thresholds(config, fields, label, hot):
    result = classify(cand(**fields), config.persona.thresholds)
    assert (result.label, result.hot) == (label, hot)


# ── 打分 ──


def test_scorecard_follows_the_persona_taste(config):
    schema = scorecard_schema(config.persona)
    assert list(schema.model_fields) == ["hook", "pet_moment", "clarity", "commerce_fit", "remakeable", "reason"]
    assert "前 2 秒" in schema.model_fields["hook"].description
    with pytest.raises(ValueError):
        schema(hook=21, pet_moment=0, clarity=0, commerce_fit=0, remakeable=0, reason="x")

    system = system_prompt(config.persona)
    assert "你是 mmu" in system and "Los Angeles, CA" in system and "en-US" in system
    assert all(text in system for text in config.persona.taste.values())


def test_score_video_sums_the_five_items_and_passes_corrections(config):
    def responder(call):
        return {"hook": 18, "pet_moment": 15, "clarity": 12, "commerce_fit": 16, "remakeable": 17, "reason": " 这只猫的眼神太到位了 "}

    llm = FakeLLM(responder=responder)
    candidate = cand(1, caption="POV: bowl #4", linked_product="Cat Fountain", units_sold=1250, plays=610_000)
    corrections = [Correction(caption="bunny zoomies", author="bunnyhaven", was="viral", now="rejected", score=74)]
    scored = score_video(
        llm, config.persona, candidate, classify(candidate, config.persona.thresholds), corrections=corrections, model="m"
    )

    assert scored.total == 78 and scored.reason == "这只猫的眼神太到位了"
    assert scored.scores == {"hook": 18, "pet_moment": 15, "clarity": 12, "commerce_fit": 16, "remakeable": 17}
    call = llm.calls[0]
    assert call.model == "m" and call.images == ()
    for text in ("POV: bowl #4", "610,000", "Cat Fountain", "1,250", "带货（同时达到爆款线）", "bunny zoomies", "认为不该收藏", "74 分"):
        assert text in call.prompt


def test_prompt_says_when_data_is_missing(config):
    candidate = VideoCandidate(url="https://www.tiktok.com/@a/video/1", author_handle="a")
    prompt = user_prompt(candidate, Classification(LABEL_VIRAL))
    assert "时长：没有数据" in prompt and "播放 没有数据" in prompt and "没有挂商品" in prompt and "互动率" not in prompt


# ── 跑完一轮 ──


def run_day(config, engine, now, llm=None):
    run_date = schedule.due_date(now, config.persona)
    return pipeline.run_scout(
        engine, config, run_date=run_date, source=FakeSource(now=now), llm=llm or FakeLLM(), now=now
    )


def test_one_round_with_fake_source_writes_three_tables(config, engine):
    now = datetime(2026, 11, 29, 6, 31, tzinfo=timezone.utc)  # 洛杉矶 11-28 22:31
    summary = run_day(config, engine, now)

    assert summary["run_date"] == "2026-11-28"
    assert summary["candidates"] > summary["after_filter"] > 0
    assert summary["favorited"] == min(summary["passed"], config.persona.daily_favorites_max) > 0
    assert {"榜单里重复", "不是英语", "时长不在范围内"} <= set(summary["dropped"])

    with Session(engine) as session:
        videos = session.exec(select(Video)).all()
        reviews = session.exec(select(ScoutReview)).all()
        metrics = session.exec(select(VideoMetrics)).all()
    assert len(videos) == len(reviews) == len(metrics) == summary["favorited"]
    for video in videos:
        assert video.url.startswith("https://example.com/") and video.author_handle and video.caption
        assert video.label in (LABEL_VIRAL, LABEL_COMMERCE) and video.local_path is None
        assert video.posted_at is not None and 7 <= video.duration <= 60
    for review in reviews:  # 每条收藏有分类、分数和理由
        assert config.persona.min_score <= review.score <= 100 and review.reason
        assert sum(review.breakdown["scores"].values()) == review.score
        assert list(review.breakdown["scores"]) == list(config.persona.taste)
        assert review.breakdown["source"] == "daily" and review.breakdown["run_date"] == "2026-11-28"
        assert review.breakdown["label"] in (LABEL_VIRAL, LABEL_COMMERCE) and review.user_override is None
    assert all(m.plays is not None for m in metrics)
    commerce = [v for v in videos if v.label == LABEL_COMMERCE]
    assert commerce and all(v.id in {m.video_id for m in metrics if m.linked_product and m.units_sold >= 1} for v in commerce)
    assert not any(v.hot for v in videos if v.label == LABEL_VIRAL)
    # 非英语、太长、太短、太旧、数据不达标的都没进来
    assert not {"perrofeliz", "longwatch", "blinkclip", "oldbutgold", "quietpost", "dogdadjoe"} & {v.author_handle for v in videos}


def test_three_days_in_a_row_each_bring_new_favorites_without_repeats(config, engine):
    """验收：连续 3 天自动入库。这里用模拟的时钟，每天 22:31（洛杉矶）跑一轮。"""
    counts = []
    llm = FakeLLM()
    for day in (27, 28, 29):
        now = datetime(2026, 11, day, 6, 31, tzinfo=timezone.utc)
        counts.append(run_day(config, engine, now, llm)["favorited"])
    assert all(n > 0 for n in counts) and counts[0] <= config.persona.daily_favorites_max

    with Session(engine) as session:
        urls = [v.url for v in session.exec(select(Video))]
        by_day: dict[str, int] = {}
        for review in session.exec(select(ScoutReview)):
            by_day[review.breakdown["run_date"]] = by_day.get(review.breakdown["run_date"], 0) + 1
        favorites = store.list_favorites(session, config.persona)
    assert len(urls) == len(set(urls)) == sum(counts)  # 收藏过的不会再收一遍
    assert by_day == {"2026-11-26": counts[0], "2026-11-27": counts[1], "2026-11-28": counts[2]}
    assert len(favorites) == sum(counts) and favorites[0].day >= favorites[-1].day


def test_scores_are_cached_so_unchanged_candidates_are_not_rescored(config, engine):
    now = datetime(2026, 11, 29, 6, 31, tzinfo=timezone.utc)
    low = FakeLLM(responder=lambda call: {"hook": 5, "pet_moment": 5, "clarity": 5, "commerce_fit": 5, "remakeable": 5, "reason": "一般"})
    first = run_day(config, engine, now, low)
    assert first["favorited"] == 0 and first["scored"] == first["classified"] > 0

    again = run_day(config, engine, now + timedelta(hours=1), low)
    assert again["scored"] == 0 and again["from_cache"] == first["classified"]
    assert len(low.calls) == first["scored"]

    cache = store.load_score_cache(config)
    assert len(cache) == first["classified"]
    store.save_score_cache(config, cache, now + timedelta(days=30), keep_days=9)
    assert store.load_score_cache(config) == {}  # 过期的清掉


def test_daily_cap_counts_across_runs_of_the_same_day(root, engine):
    path = root / "personas/mmu.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["daily_favorites_max"] = 5
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    config = load_config(root=root)
    now = datetime(2026, 11, 29, 6, 31, tzinfo=timezone.utc)

    first = run_day(config, engine, now)
    assert first["favorited"] == 5 and first["passed"] > 5
    with Session(engine) as session:
        scores = sorted((r.score for r in session.exec(select(ScoutReview))), reverse=True)
    second = run_day(config, engine, now + timedelta(minutes=30))  # 同一天再跑一次
    assert second["favorited"] == 0 and second["scored"] == 0
    third = run_day(config, engine, now + timedelta(days=1))  # 第二天，昨天没排上的接着排
    assert third["favorited"] == 5
    with Session(engine) as session:
        yesterday = [r.score for r in session.exec(select(ScoutReview)) if r.breakdown["run_date"] == "2026-11-28"]
    assert sorted(yesterday, reverse=True) == scores and min(scores) >= config.persona.min_score


def test_scout_run_job_goes_through_the_worker(config, engine):
    with Session(engine) as session:
        job_id = jobs.enqueue(session, "scout_run", {"date": "2026-11-28", "trigger": "manual"}).id
    assert run_once(engine, config) is True
    with Session(engine) as session:
        job = session.get(Job, job_id)
        assert job.status == JOB_DONE and job.result["favorited"] > 0 and job.result["run_date"] == "2026-11-28"


# ── 纠正记录 ──


def test_override_is_recorded_and_fed_into_the_next_scoring(config, engine):
    now = datetime(2026, 11, 29, 6, 31, tzinfo=timezone.utc)
    run_day(config, engine, now)
    with Session(engine) as session:
        favorites = store.list_favorites(session, config.persona)
        viral = next(f for f in favorites if f.video.label == LABEL_VIRAL)
        commerce = next(f for f in favorites if f.video.label == LABEL_COMMERCE and f.video.hot)
        viral_id, viral_caption = viral.video.id, viral.video.caption
        commerce_id, commerce_caption = commerce.video.id, commerce.video.caption
        store.set_override(session, viral.video, viral.review, LABEL_COMMERCE)
        store.set_override(session, commerce.video, commerce.review, "rejected")
        with pytest.raises(ValueError):
            store.set_override(session, viral.video, viral.review, "funny")

    with Session(engine) as session:
        video, review = session.get(Video, viral_id), store.latest_review(session, viral_id)
        assert (video.label, review.user_override, review.breakdown["label"]) == (LABEL_COMMERCE, LABEL_COMMERCE, LABEL_VIRAL)
        video2, review2 = session.get(Video, commerce_id), store.latest_review(session, commerce_id)
        assert (video2.label, video2.hot, review2.user_override) == (LABEL_COMMERCE, True, "rejected")  # 移出不改分类
        corrections = store.recent_corrections(session)
    assert {(c.was, c.now) for c in corrections} == {(LABEL_VIRAL, LABEL_COMMERCE), (LABEL_COMMERCE, "rejected")}
    assert {c.caption for c in corrections} == {viral_caption, commerce_caption}

    # 下一轮打分的提示里带着这两条
    llm = FakeLLM()
    run_day(config, engine, now + timedelta(days=1), llm)
    assert llm.calls
    prompt = llm.calls[0].prompt
    assert viral_caption in prompt and "改成了带货" in prompt
    assert commerce_caption in prompt and "认为不该收藏" in prompt

    # 改回原来的分类 = 撤销纠正
    with Session(engine) as session:
        video, review = session.get(Video, viral_id), store.latest_review(session, viral_id)
        store.set_override(session, video, review, LABEL_VIRAL)
        assert session.get(Video, viral_id).label == LABEL_VIRAL
        assert len(store.recent_corrections(session)) == 1


# ── 时区换算与定时 ──


def at_la(year, month, day, hour, minute) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=LA).astimezone(timezone.utc)


def test_due_date_uses_los_angeles_time(config):
    persona = config.persona  # 每天 22:30
    assert schedule.run_time(persona) == time(22, 30)
    assert schedule.due_date(at_la(2026, 11, 28, 22, 29), persona) == date(2026, 11, 27)
    assert schedule.due_date(at_la(2026, 11, 28, 22, 30), persona) == date(2026, 11, 28)
    # 洛杉矶 22:30 在 UTC 是第二天早上：冬令时 06:30，夏令时 05:30
    assert schedule.due_date(datetime(2026, 11, 29, 6, 30, tzinfo=timezone.utc), persona) == date(2026, 11, 28)
    assert schedule.due_date(datetime(2026, 11, 29, 6, 29, tzinfo=timezone.utc), persona) == date(2026, 11, 27)
    assert schedule.due_date(datetime(2026, 7, 2, 5, 30, tzinfo=timezone.utc), persona) == date(2026, 7, 1)
    assert schedule.due_date(datetime(2026, 7, 2, 5, 29, tzinfo=timezone.utc), persona) == date(2026, 6, 30)
    # 北京时间下午两点半 = 洛杉矶前一天晚上 22:30（冬令时）
    beijing = datetime(2026, 11, 29, 14, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert schedule.due_date(beijing, persona) == date(2026, 11, 28)


def test_next_run_and_trigger_are_in_los_angeles_time(config):
    persona = config.persona
    upcoming = schedule.next_run(at_la(2026, 11, 28, 9, 0), persona)
    assert upcoming.isoformat() == "2026-11-28T22:30:00-08:00"
    assert schedule.next_run(at_la(2026, 11, 28, 22, 30), persona).isoformat() == "2026-11-29T22:30:00-08:00"
    assert schedule.next_run(at_la(2026, 7, 1, 23, 0), persona).isoformat() == "2026-07-02T22:30:00-07:00"

    trigger = schedule.trigger(persona)
    fire = trigger.get_next_fire_time(None, at_la(2026, 11, 28, 9, 0))
    assert fire.astimezone(timezone.utc) == datetime(2026, 11, 29, 6, 30, tzinfo=timezone.utc)
    # 夏令时切换那天（2026-11-01 凌晨）前后，都是当地 22:30
    following = [trigger.get_next_fire_time(None, at_la(2026, 10, d, 23, 0)) for d in (30, 31)]
    assert [f.astimezone(LA).strftime("%m-%d %H:%M %z") for f in following] == ["10-31 22:30 -0700", "11-01 22:30 -0800"]


def test_favorites_are_grouped_by_los_angeles_date(config):
    persona = config.persona
    assert store.local_date(datetime(2026, 11, 29, 6, 31, tzinfo=timezone.utc), persona) == date(2026, 11, 28)
    assert store.local_date(datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc), persona) == date(2026, 11, 29)


def test_missed_run_is_caught_up_once_on_start(config, engine):
    morning = at_la(2026, 11, 29, 9, 0)  # 昨晚 22:30 那次没跑（电脑关着）
    job = schedule.catch_up(engine, config, now=morning)
    assert job is not None and job.payload == {"date": "2026-11-28", "trigger": "catch_up"}
    assert schedule.catch_up(engine, config, now=morning) is None  # 再启动一次不会重复补
    assert schedule.catch_up(engine, config, now=at_la(2026, 11, 29, 22, 29)) is None

    # 到点：排今天的；同一天不重复
    tonight = at_la(2026, 11, 29, 22, 30)
    fired = schedule.fire(engine, config, now=tonight)
    assert fired.payload == {"date": "2026-11-29", "trigger": "schedule"}
    assert schedule.fire(engine, config, now=tonight + timedelta(seconds=5)) is None
    assert schedule.catch_up(engine, config, now=tonight + timedelta(hours=2)) is None

    # 手动跑的那次不占定时的名额
    with Session(engine) as session:
        jobs.enqueue(session, "scout_run", {"date": "2026-11-30", "trigger": "manual"})
    assert schedule.fire(engine, config, now=at_la(2026, 11, 30, 22, 30)) is not None

    # 连续几天都没开机：只补最近的那一次
    late = schedule.catch_up(engine, config, now=at_la(2026, 12, 5, 8, 0))
    assert late.payload["date"] == "2026-12-04"
    with Session(engine) as session:
        dates = sorted(j.payload["date"] for j in session.exec(select(Job).where(Job.type == "scout_run")) if j.payload["trigger"] != "manual")
    assert dates == ["2026-11-28", "2026-11-29", "2026-11-30", "2026-12-04"]


def test_scheduler_starts_with_one_daily_job(config, engine):
    scheduler = schedule.start_scheduler(engine, config)
    try:
        (job,) = scheduler.get_jobs()
        assert job.id == "scout_run" and str(job.trigger.timezone) == "America/Los_Angeles"
        assert job.next_run_time.astimezone(LA).strftime("%H:%M") == "22:30"
    finally:
        scheduler.shutdown(wait=False)


# ── 与 inbox 里的文件配对 ──


def _favorite(session, n: int, label=LABEL_VIRAL) -> Video:
    candidate = cand(n)
    return store.save_favorite(session, candidate, Classification(label), None, source="manual", run_date=date(2026, 11, 28))


def test_inbox_files_are_matched_by_the_video_id_in_the_name(config, engine, monkeypatch):
    config.ensure_dirs()
    monkeypatch.setattr(store, "INBOX_SETTLE_SEC", 0)
    inbox = config.data_dir / "inbox"
    make_test_video(inbox / "tiktok_7390000000001_hd.mp4", [("red", 1.0), ("pattern", 1.0)], size=(180, 320))
    make_test_video(inbox / "random-name.mp4", [("blue", 1.0)], size=(180, 320))
    (inbox / "7390000000002.mp4").write_bytes(b"not a video")
    for extra in inbox.glob("*.json"):
        extra.unlink()

    with Session(engine) as session:
        first, second, third = _favorite(session, 1), _favorite(session, 2, LABEL_COMMERCE), _favorite(session, 3)
        waiting = store.waiting_for_file(session)
        assert {v.id for v in waiting} == {first.id, second.id, third.id}
        assert store.guess_match(inbox / "tiktok_7390000000001_hd.mp4", waiting).id == first.id
        assert store.guess_match(inbox / "random-name.mp4", waiting) is None

        paired = store.pair_inbox(session, config)
        assert paired == [("tiktok_7390000000001_hd.mp4", first.id)]  # 坏文件和认不出的留在原地
        video = session.get(Video, first.id)
        assert video.local_path == "library/viral/v_0001" and video.duration == pytest.approx(2.0, abs=0.1)
        assert (config.data_dir / video.local_path / "source.mp4").is_file()
        assert sorted(p.name for p in store.inbox_files(config)) == ["7390000000002.mp4", "random-name.mp4"]

        # 认不出的可以手动指定
        store.attach_file(session, config, session.get(Video, third.id), inbox / "random-name.mp4")
        assert session.get(Video, third.id).local_path == "library/viral/v_0003"
        with pytest.raises(Exception, match="已经有本地文件"):
            store.attach_file(session, config, session.get(Video, third.id), inbox / "7390000000002.mp4")
        assert [v.id for v in store.waiting_for_file(session)] == [second.id]


def test_files_still_being_copied_are_left_alone(config, engine):
    config.ensure_dirs()
    make_test_video(config.data_dir / "inbox" / "7390000000001.mp4", [("red", 1.0)], size=(180, 320))
    with Session(engine) as session:
        _favorite(session, 1)
        assert store.pair_inbox(session, config) == []  # 刚写完的文件先不动
        assert len(store.inbox_files(config)) == 1


def test_scout_score_job_uses_keyframes_and_transcript_when_available(config, engine, tmp_path, monkeypatch):
    from app.storyboard.importer import import_video

    path = tmp_path / "clip.mp4"
    make_test_video(path, [("red", 1.0), ("pattern", 1.0), ("blue", 1.0)], size=(180, 320), audio=None)
    with Session(engine) as session:
        video, _job = import_video(session, config, file=path, filename="clip.mp4", label=LABEL_VIRAL, caption="cat vs bowl")
        session.add(ScoutReview(video_id=video.id, score=0, breakdown={"scores": {}, "source": "manual", "label": LABEL_VIRAL, "pending": True}))
        session.commit()
        video_id = video.id
        jobs.enqueue(session, "scout_score", {"video_id": video_id})

    llm = FakeLLM()
    monkeypatch.setattr(pipeline, "get_llm", lambda config: llm)
    while run_once(engine, config):  # 先拆解，再打分
        pass

    with Session(engine) as session:
        review = store.latest_review(session, video_id)
        assert review.breakdown["pending"] is False and review.score == sum(review.breakdown["scores"].values()) > 0
        assert review.reason and review.breakdown["source"] == "manual"
    (call,) = llm.calls
    assert len(call.images) == 3 and all(p.is_file() for p in call.images)
    assert "上面的图是这条视频的关键帧" in call.prompt and "cat vs bowl" in call.prompt
    assert call.model == config.settings.llm.batch_model
