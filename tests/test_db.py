from __future__ import annotations

from sqlalchemy import inspect
from sqlmodel import Session, select

from app.db import init_db, make_engine
from app.db.models import TABLE_NAMES, Job, ScoutReview, Video, VideoMetrics


def test_first_start_creates_all_eleven_tables(config):
    assert not config.db_path.exists()
    engine = make_engine(config.db_path)
    init_db(engine)
    assert config.db_path.exists()
    assert len(TABLE_NAMES) == 11
    assert set(inspect(engine).get_table_names()) == set(TABLE_NAMES)
    engine.dispose()


def test_spec_columns_exist(engine):
    expected = {
        "videos": {"url", "author_handle", "caption", "duration", "posted_at", "label", "local_path"},
        "video_metrics": {"video_id", "captured_at", "plays", "likes", "comments", "shares", "linked_product", "units_sold"},
        "scout_reviews": {"video_id", "score", "breakdown", "reason", "user_override"},
        "storyboards": {"video_id", "version", "json_path", "edited_by_user"},
        "projects": {"storyboard_id", "product_name", "selling_points", "status"},
        "asset_segments": {"project_id", "path", "start", "end", "tags"},
        "renders": {"project_id", "version", "path", "qc_report", "approved"},
        "publish_jobs": {"render_id", "level", "scheduled_at", "status", "remote_id"},
        "creators": {"handle", "followers", "avg_plays", "is_affiliate", "email", "status", "next_follow_up"},
        "outreach": {"creator_id", "channel", "body", "sent_at", "reply_at"},
        "jobs": {"type", "payload", "status", "attempts", "error"},
    }
    inspector = inspect(engine)
    for table, columns in expected.items():
        actual = {c["name"] for c in inspector.get_columns(table)}
        assert columns <= actual, f"{table} 缺少 {columns - actual}"


def test_init_db_keeps_existing_data(config):
    engine = make_engine(config.db_path)
    init_db(engine)
    with Session(engine) as session:
        session.add(Job(type="echo", payload={"n": 1}))
        session.commit()
    engine.dispose()

    engine = make_engine(config.db_path)  # 第二次启动
    init_db(engine)
    with Session(engine) as session:
        assert session.exec(select(Job)).one().payload == {"n": 1}
    engine.dispose()


def test_json_columns_round_trip(engine):
    with Session(engine) as session:
        video = Video(url="https://example.com/v/1", author_handle="goldenmax", label="commerce", hot=True)
        session.add(video)
        session.commit()
        session.refresh(video)
        session.add(VideoMetrics(video_id=video.id, plays=1_200_000, units_sold=3400))
        breakdown = {"hook": 18, "pet_moment": 16, "clarity": 15, "commerce_fit": 17, "remakeable": 14}
        session.add(ScoutReview(video_id=video.id, score=80, breakdown=breakdown, reason="开头两秒就有反差"))
        session.commit()

    with Session(engine) as session:
        review = session.exec(select(ScoutReview)).one()
        assert review.breakdown["hook"] == 18
        assert sum(review.breakdown.values()) == review.score
        assert review.user_override is None


def test_datetimes_are_stored_and_read_back_as_utc(engine):
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    import pytest
    from sqlalchemy.exc import StatementError

    la_evening = datetime(2026, 11, 28, 22, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
    with Session(engine) as session:
        session.add(Video(url="https://example.com/v/2", posted_at=la_evening))
        session.commit()
    with Session(engine) as session:
        video = session.exec(select(Video)).one()
        assert video.posted_at == la_evening
        assert video.posted_at.utcoffset() == timedelta(0)
        assert video.posted_at.hour == 6  # 洛杉矶 22:30 是次日 UTC 06:30
        assert datetime.now(timezone.utc) - video.created_at < timedelta(minutes=1)

    with Session(engine) as session, pytest.raises(StatementError):
        session.add(Video(url="https://example.com/v/3", posted_at=datetime(2026, 11, 28, 22, 30)))
        session.commit()
