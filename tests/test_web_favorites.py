"""M3 的操作台部分：收藏夹页、筛选、改分类、手动收藏、拆解、加入达人库、inbox 配对、现在跑一次。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db.models import JOB_QUEUED, LABEL_COMMERCE, LABEL_VIRAL, Creator, Job, ScoutReview, Video, VideoMetrics
from app.scout import store
from app.web.main import create_app
from app.worker import run_once
from tests.fixtures.make_video import make_test_video


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app, follow_redirects=False) as client:
        yield client
    app.state.engine.dispose()


def run_jobs(client, config) -> None:
    while run_once(client.app.state.engine, config):
        pass


@pytest.fixture
def filled(client, config):
    """跑过一轮选片的收藏夹。"""
    assert client.post("/favorites/run").status_code == 303
    run_jobs(client, config)
    return client


def favorites(client, config) -> list[store.Favorite]:
    with Session(client.app.state.engine) as session:
        items = store.list_favorites(session, config.persona)
        for item in items:  # 会话关掉之后还要读这些字段
            _ = (item.video.id, item.video.label, item.video.hot, item.video.caption, item.video.author_handle,
                 item.video.url, item.video.local_path, item.review.score, item.review.user_override, item.review.breakdown)  # fmt: skip
        return items


def queued(client, job_type: str) -> list[Job]:
    with Session(client.app.state.engine) as session:
        return list(session.exec(select(Job).where(Job.type == job_type, Job.status == JOB_QUEUED)).all())


def test_empty_page_explains_itself(client):
    page = client.get("/favorites")
    assert page.status_code == 200
    for text in ("mmu 今天收藏了 0 条", "今天还没有收藏", "下一次选片", "收藏夹还是空的", "假数据源", "假模型", "手动收藏一条", "现在跑一次"):
        assert text in page.text
    assert "data-autorefresh" not in page.text


def test_run_now_queues_once_and_fills_the_page(client, config):
    assert client.post("/favorites/run").status_code == 303
    assert "error=" in client.post("/favorites/run").headers["location"]  # 已经有一轮在排队
    (job,) = queued(client, "scout_run")
    assert job.payload["trigger"] == "manual"
    waiting = client.get("/favorites").text
    assert "data-autorefresh" in waiting and "排队中" in waiting and 'action="/favorites/run' not in waiting

    run_jobs(client, config)
    items = favorites(client, config)
    page = client.get("/favorites").text
    assert f"mmu 今天收藏了 {len(items)} 条" in page and len(items) > 0
    assert "data-autorefresh" not in page and "上一轮（" in page and f"收藏 {len(items)} 条" in page
    top = items[0]
    assert top.video.caption in page and top.review.reason in page and f'id="v{top.video.id}"' in page
    assert f">{top.review.score}<" in page and f'href="{top.video.url}"' in page
    assert page.count('class="panel fav ') == len(items)
    assert "拆解（还没有本地文件）" in page and "加入达人库" in page


def test_filters_by_day_label_and_rejected(filled, config):
    client = filled
    items = favorites(client, config)
    day = items[0].day.isoformat()
    commerce = [f for f in items if f.video.label == LABEL_COMMERCE]
    viral = [f for f in items if f.video.label == LABEL_VIRAL]
    assert commerce and viral

    assert client.get(f"/favorites?day={day}").text.count('class="panel fav ') == len(items)
    assert client.get("/favorites?day=2020-01-01").text.count('class="panel fav ') == 0
    assert "这个筛选条件下没有收藏" in client.get("/favorites?day=2020-01-01").text
    only_commerce = client.get("/favorites?label=commerce").text
    assert only_commerce.count('class="panel fav ') == len(commerce)
    assert all(f'id="v{f.video.id}"' not in only_commerce for f in viral)
    assert client.get("/favorites?label=viral").text.count('class="panel fav ') == len(viral)
    assert client.get("/favorites?show=rejected").text.count('class="panel fav ') == 0


def test_changing_the_label_is_recorded(filled, config):
    client = filled
    items = favorites(client, config)
    target = next(f for f in items if f.video.label == LABEL_VIRAL)
    removed = next(f for f in items if f.video.label == LABEL_COMMERCE)

    response = client.post(f"/favorites/{target.video.id}/label?label=viral", data={"label": "commerce"})
    assert response.status_code == 303 and response.headers["location"] == f"/favorites?label=viral#v{target.video.id}"
    client.post(f"/favorites/{removed.video.id}/label", data={"label": "rejected"})
    assert "error=" in client.post(f"/favorites/{target.video.id}/label", data={"label": "funny"}).headers["location"]
    assert client.post("/favorites/9999/label", data={"label": "viral"}).status_code == 404

    with Session(client.app.state.engine) as session:
        review = store.latest_review(session, target.video.id)
        assert session.get(Video, target.video.id).label == LABEL_COMMERCE
        assert (review.user_override, review.breakdown["label"]) == (LABEL_COMMERCE, LABEL_VIRAL)
        assert store.latest_review(session, removed.video.id).user_override == "rejected"
        assert len(store.recent_corrections(session)) == 2

    page = client.get("/favorites").text
    assert "我改成：带货" in page and f'id="v{removed.video.id}"' not in page and "另有 1 条被你移出" in page
    assert f"mmu 今天收藏了 {len(items) - 1} 条" in page
    gone = client.get("/favorites?show=rejected").text
    assert gone.count('class="panel fav ') == 1 and f'id="v{removed.video.id}"' in gone and "我改成：不该收藏" in gone


def test_manual_favorite_by_link(client, config):
    known = "https://example.com/@catmomlily/video/7392"  # 假数据源里有这条：播放 85 万，没挂商品
    response = client.post("/favorites/add", data={"url": known + "/?utm=1", "label": "", "caption": ""})
    assert response.status_code == 303 and "notice=" in response.headers["location"]
    assert "error=" in client.post("/favorites/add", data={"url": known}).headers["location"]  # 不重复收

    with Session(client.app.state.engine) as session:
        video = session.exec(select(Video)).one()
        review = session.exec(select(ScoutReview)).one()
        metrics = session.exec(select(VideoMetrics)).one()
        assert (video.url, video.author_handle, video.label, video.hot) == (known, "catmomlily", LABEL_VIRAL, False)
        assert metrics.plays == 850_000 and review.breakdown["pending"] is True and review.breakdown["source"] == "manual"
    pending = client.get("/favorites").text
    assert "打分中" in pending and "我手动收的" in pending and "data-autorefresh" in pending
    assert "mmu 今天收藏了 0 条" in pending  # 我手动收的不算 mmu 收的

    (job,) = queued(client, "scout_score")
    run_jobs(client, config)
    with Session(client.app.state.engine) as session:
        review = session.exec(select(ScoutReview)).one()
        assert review.breakdown["pending"] is False and review.score > 0 and review.reason
    assert "打分中" not in client.get("/favorites").text


def test_manual_favorite_needs_a_label_when_data_is_missing(client, config):
    unknown = "https://www.tiktok.com/@somebody/video/7391234567890"
    refused = client.post("/favorites/add", data={"url": unknown})
    assert "error=" in refused.headers["location"]
    assert f'value="{unknown}"' in client.get(refused.headers["location"]).text  # 刚填的链接还在
    assert "error=" in client.post("/favorites/add", data={}).headers["location"]
    assert "error=" in client.post("/favorites/add", data={"url": "javascript:alert(1)", "label": "viral"}).headers["location"]
    with Session(client.app.state.engine) as session:
        assert session.exec(select(Video)).all() == []

    ok = client.post("/favorites/add", data={"url": unknown, "label": "commerce", "caption": "同行的饮水机视频"})
    assert "notice=" in ok.headers["location"]
    with Session(client.app.state.engine) as session:
        video = session.exec(select(Video)).one()
        assert (video.url, video.author_handle, video.label, video.caption) == (unknown, "somebody", LABEL_COMMERCE, "同行的饮水机视频")
    run_jobs(client, config)
    page = client.get("/favorites").text
    assert "同行的饮水机视频" in page and "播放 —" in page


def test_manual_favorite_by_file_is_imported_scored_and_ready(client, config, tmp_path):
    path = tmp_path / "clip.mp4"
    make_test_video(path, [("red", 1.0), ("pattern", 1.0)], size=(180, 320), audio=None)
    assert "error=" in client.post(
        "/favorites/add", data={"label": "viral"}, files={"file": ("notes.txt", b"hello", "text/plain")}
    ).headers["location"]
    assert "error=" in client.post(
        "/favorites/add", data={}, files={"file": ("clip.mp4", path.read_bytes(), "video/mp4")}
    ).headers["location"]  # 只有文件没有数据，要自己选分类

    response = client.post(
        "/favorites/add",
        data={"label": "viral", "caption": "朋友发来的猫视频"},
        files={"file": ("clip.mp4", path.read_bytes(), "video/mp4")},
    )
    assert "notice=" in response.headers["location"]
    assert len(queued(client, "storyboard")) == 1 and len(queued(client, "scout_score")) == 1
    run_jobs(client, config)

    (item,) = favorites(client, config)
    assert item.video.local_path == "library/viral/v_0001" and item.video.url is None
    assert item.storyboard_version == 1 and item.review.score > 0
    page = client.get("/favorites").text
    assert "朋友发来的猫视频" in page and "看分镜（第 1 版）" in page and 'href="/storyboards/1"' in page
    assert list(config.data_dir.glob(".upload-*")) == []


def test_storyboard_button_needs_a_local_file(filled, config, monkeypatch):
    client = filled
    monkeypatch.setattr(store, "INBOX_SETTLE_SEC", 0)
    item = favorites(client, config)[0]
    blocked = client.post(f"/favorites/{item.video.id}/storyboard")
    assert "error=" in blocked.headers["location"] and queued(client, "storyboard") == []

    # 把文件放进 inbox：页面列出来，手动配对
    inbox = config.data_dir / "inbox"
    make_test_video(inbox / "saved-video.mp4", [("red", 1.0), ("pattern", 1.0)], size=(180, 320), audio=None)
    (inbox / "saved-video.json").unlink()
    page = client.get("/favorites").text
    assert "saved-video.mp4" in page and "inbox 里有 1 个文件" in page
    assert "error=" in client.post("/favorites/inbox/pair", data={"file": "../app.db", "video_id": item.video.id}).headers["location"]
    paired = client.post("/favorites/inbox/pair", data={"file": "saved-video.mp4", "video_id": item.video.id})
    assert "notice=" in paired.headers["location"] and not (inbox / "saved-video.mp4").exists()

    assert f'action="/favorites/{item.video.id}/storyboard"' in client.get("/favorites").text
    go = client.post(f"/favorites/{item.video.id}/storyboard")
    assert go.headers["location"] == f"/storyboards/{item.video.id}"
    client.post(f"/favorites/{item.video.id}/storyboard")  # 连点两次只排一个
    assert len(queued(client, "storyboard")) == 1
    run_jobs(client, config)
    assert client.get(f"/storyboards/{item.video.id}").status_code == 200
    assert f"看分镜（第 1 版）" in client.get("/favorites").text


def test_auto_pair_button_matches_by_file_name(client, config, monkeypatch):
    monkeypatch.setattr(store, "INBOX_SETTLE_SEC", 0)
    client.post("/favorites/add", data={"url": "https://www.tiktok.com/@somebody/video/7391234567890", "label": "viral"})
    inbox = config.data_dir / "inbox"
    make_test_video(inbox / "7391234567890.mp4", [("red", 1.0)], size=(180, 320), audio=None)
    assert "文件名里的编号对得上这一条" in client.get("/favorites").text

    response = client.post("/favorites/inbox/auto")
    assert "notice=" in response.headers["location"]
    (item,) = favorites(client, config)
    assert item.video.local_path == "library/viral/v_0001"


def test_add_author_to_creators_fills_what_the_source_knows(client, config):
    client.post("/favorites/add", data={"url": "https://example.com/@goldenmax/video/7391"})  # 假数据源认识这位作者
    client.post("/favorites/add", data={"url": "https://www.tiktok.com/@somebody/video/7391234567890", "label": "viral"})
    by_author = {f.video.author_handle: f.video.id for f in favorites(client, config)}

    assert "notice=" in client.post(f"/favorites/{by_author['goldenmax']}/creator").headers["location"]
    client.post(f"/favorites/{by_author['goldenmax']}/creator")  # 重复点不会建两份
    client.post(f"/favorites/{by_author['somebody']}/creator")
    with Session(client.app.state.engine) as session:
        creators = {c.handle: c for c in session.exec(select(Creator))}
    assert set(creators) == {"goldenmax", "somebody"}
    first = creators["goldenmax"]
    assert (first.followers, first.is_affiliate, first.status, first.source_video_id) == (
        420_000, True, "to_contact", by_author["goldenmax"],
    )  # fmt: skip
    second = creators["somebody"]
    assert second.followers is None and second.is_affiliate is None  # 数据源查不到的留空，不猜
    assert second.profile_url == "https://www.tiktok.com/@somebody"
    page = client.get("/favorites").text
    assert page.count("作者已在达人库") == 2 and 'action="/favorites/1/creator' not in page
