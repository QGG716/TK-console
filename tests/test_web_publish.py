"""M4 的操作台部分：发布队列页、L0 到 L2 的确认与回写、设置页里的发布设置、账号和授权。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.config import load_config
from app.db.models import Job, PublishJob
from app.publish import service, settings
from app.tiktok import oauth
from app.tiktok.tokens import TokenSet, TokenStore
from app.web import publish as web_publish
from app.web.main import create_app
from tests.fixtures.make_video import make_test_video
from tests.test_publish import approved_render


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app, follow_redirects=False) as client:
        yield client
    app.state.engine.dispose()


def new_job(client, config, **kwargs) -> int:
    with Session(client.app.state.engine) as session:
        return approved_render(session, config, **kwargs).id


def job(client, job_id: int) -> PublishJob:
    with Session(client.app.state.engine) as session:
        row = session.get(PublishJob, job_id)
        _ = row.details, row.scheduled_at
        return row


def add_account(client, name: str, **connect) -> None:
    assert "notice=" in client.post("/settings/accounts/add", data={"name": name}).headers["location"]
    if connect:
        assert "notice=" in client.post("/publish/tiktok/connect", data={"account": name, **connect}).headers["location"]


def set_level(client, config, **levels) -> None:
    publish = settings.current(config)
    data = {"daily_limit": publish.daily_limit, "start": publish.window.start, "end": publish.window.end}
    data.update({f"level.{name}": level for name, level in levels.items()})
    response = client.post("/settings/publish", data=data)
    assert "notice=" in response.headers["location"], unquote(response.headers["location"])


def message(response) -> str:
    return unquote(response.headers["location"])


# ── 队列页与 L0 ──


def test_empty_queue_explains_itself(client):
    page = client.get("/publish")
    assert page.status_code == 200
    for text in ("队列是空的", "你不点确认，任何东西都不会发出去", "每个账号每天最多 2 条", "假的 TikTok 客户端"):
        assert text in page.text


def test_l0_is_usable_right_away_without_any_account(client, config):
    job_id = new_job(client, config, ai=True)
    page = client.get("/publish").text  # 打开页面时自动补上内容和排期
    assert "待你确认" in page and "L0 手动" in page and "确认，把材料写到 outbox" in page
    assert "My picky cat finally drinks #catsoftiktok #petfountain" in page and "含 AI 镜头" in page
    assert "/media/projects/p_0001/renders/render_v1.mp4" in page and "洛杉矶时间" in page
    assert job(client, job_id).scheduled_at is not None

    assert client.post(f"/publish/{job_id}/confirm").status_code == 303
    row = job(client, job_id)
    assert row.status == "pushed" and (config.data_dir / row.details["outbox"] / "发布说明.md").is_file()
    page = client.get("/publish").text
    assert "已推送" in page and f"data/{row.details['outbox']}" in page and "已手动发布" in page
    assert "打开“AI 生成内容”标注" in page and "data-autorefresh" not in page

    assert "error=" in client.post(f"/publish/{job_id}/confirm").headers["location"]  # 不能确认两次
    assert client.post(f"/publish/{job_id}/done").status_code == 303
    assert job(client, job_id).status == "published"
    page = client.get("/publish").text
    assert "已发布" in page and "已手动发布" not in page
    assert client.post("/publish/999/done").status_code == 404
    with Session(client.app.state.engine) as session:
        assert session.exec(select(Job)).all() == []  # L0 不产生任何后台任务


# ── 设置页 ──


def test_settings_page_edits_limits_window_and_accounts(client, config, root):
    page = client.get("/settings").text
    assert 'name="daily_limit"' in page and 'value="17:00"' in page and "添加一个发布账号" in page

    add_account(client, "my_shop")
    assert "只能用字母" in message(client.post("/settings/accounts/add", data={"name": "bad name"}))
    assert "不能重复" in message(client.post("/settings/accounts/add", data={"name": "my_shop"}))
    response = client.post("/settings/publish", data={"daily_limit": "3", "start": "16:00", "end": "20:00", "level.my_shop": "L0"})
    assert "notice=" in response.headers["location"]

    saved = load_config(root=root).settings.publish  # 写进了文件，重启后也是它
    assert (saved.daily_limit, saved.window.start, saved.window.end) == (3, "16:00", "20:00")
    assert [(a.name, a.level) for a in saved.accounts] == [("my_shop", "L0")]
    page = client.get("/settings").text
    assert 'value="16:00"' in page and "my_shop" in page and "没有连接" in page

    for bad in ({"daily_limit": "-1"}, {"daily_limit": "many"}, {"start": "25:00"}, {"start": "21:00", "end": "17:00"}):
        data = {"daily_limit": "3", "start": "16:00", "end": "20:00", "level.my_shop": "L0", **bad}
        assert "error=" in client.post("/settings/publish", data=data).headers["location"]
    assert load_config(root=root).settings.publish == saved


def test_level_cannot_be_raised_above_what_the_connection_allows(client, config):
    add_account(client, "shop")
    refused = client.post("/settings/publish", data={"daily_limit": "2", "start": "17:00", "end": "21:00", "level.shop": "L1"})
    assert "最高只能用到 L0" in message(refused)

    add_account(client, "shop2", direct="")  # 连接，只要草稿箱的权限
    set_level(client, config, shop="L0", shop2="L1")
    assert "最高只能用到 L1" in message(
        client.post("/settings/publish", data={"daily_limit": "2", "start": "17:00", "end": "21:00", "level.shop2": "L2"})
    )
    page = client.get("/settings").text
    assert "已连接" in page and "video.upload" in page and "记一个假授权" in page

    client.post("/publish/tiktok/disconnect", data={"account": "shop2"})
    assert service.level_for(config, "shop2") == "L0"  # 断开后定的是 L1，实际只能按 L0 发
    assert "定的是 L1，但现在只能按 L0 发" in client.get("/settings").text


def test_account_with_unfinished_jobs_cannot_be_removed(client, config):
    add_account(client, "shop", direct="")
    set_level(client, config, shop="L1")
    job_id = new_job(client, config)
    client.get("/publish")
    assert job(client, job_id).account == "shop"
    assert "还有 1 条没发完的任务" in message(client.post("/settings/accounts/remove", data={"name": "shop"}))

    client.post(f"/publish/{job_id}/account", data={"account": ""})
    assert "notice=" in client.post("/settings/accounts/remove", data={"name": "shop"}).headers["location"]
    assert settings.current(config).accounts == [] and TokenStore(config.data_dir).get("shop") is None


# ── L1 ──


def test_l1_confirm_then_worker_pushes_then_done(client, config, monkeypatch):
    add_account(client, "shop", direct="")
    set_level(client, config, shop="L1")
    job_id = new_job(client, config)
    page = client.get("/publish").text
    assert "L1 草稿箱" in page and "确认，到点推到收件箱" in page and "不会公开发布" in page

    client.post(f"/publish/{job_id}/confirm", data={"send_now": "1"})
    row = job(client, job_id)
    assert row.status == "pending" and row.confirmed_at is not None
    page = client.get("/publish").text
    assert "已确认，等发布时间" in page and "撤回确认" in page and "data-autorefresh" in page

    # worker 的定时到了：推送，再查结果
    engine = client.app.state.engine
    assert service.tick(engine, config) == {"push": 1, "poll": 0}
    from app.worker import run_once

    assert run_once(engine, config) is True
    assert job(client, job_id).status == "pushed"
    assert "平台处理中" in client.get("/publish").text
    assert "error=" in client.post(f"/publish/{job_id}/done").headers["location"]  # 还没到收件箱

    later = datetime.now(timezone.utc) + timedelta(minutes=1)
    assert service.tick(engine, config, later) == {"push": 0, "poll": 1}
    assert run_once(engine, config) is True
    page = client.get("/publish").text
    assert "已经在 <strong>shop</strong> 的收件箱里" in page and "已在 App 里发布" in page and "选一段音乐，挂上商品（Cat Fountain）" in page
    client.post(f"/publish/{job_id}/done")
    assert job(client, job_id).status == "published"


def test_unconfirm_and_retry_buttons(client, config):
    add_account(client, "shop", direct="")
    set_level(client, config, shop="L1")
    job_id = new_job(client, config)
    client.get("/publish")
    client.post(f"/publish/{job_id}/confirm")
    assert "error=" in client.post(f"/publish/{job_id}/account", data={"account": ""}).headers["location"]
    client.post(f"/publish/{job_id}/unconfirm")
    assert job(client, job_id).confirmed_at is None

    with Session(client.app.state.engine) as session:
        row = session.get(PublishJob, job_id)
        row.status, row.error = "failed", "账号 shop 的授权过期了，请在设置页重新连接"
        session.add(row)
        session.commit()
    page = client.get("/publish").text
    assert "需要你看一下" in page and "授权过期了" in page and "重试" in page
    client.post(f"/publish/{job_id}/retry")
    assert job(client, job_id).status == "pending"


# ── L2：发布确认页 ──


@pytest.fixture
def l2(client, config, tmp_path):
    add_account(client, "shop", direct="1")
    set_level(client, config, shop="L2")
    job_id = new_job(client, config, ai=True)
    client.get("/publish")
    # 确认页要读成片的时长，放一个真的视频
    make_test_video(config.data_dir / "projects/p_0001/renders/render_v1.mp4", [("gradients", 2.0)], size=(180, 320))
    return job_id


def test_l2_confirm_page_follows_the_content_sharing_guidelines(client, config, l2):
    job_id = l2
    assert "去发布确认页" in client.get("/publish").text
    assert client.post(f"/publish/{job_id}/confirm").headers["location"] == f"/publish/{job_id}/confirm"  # 不能一键确认
    assert job(client, job_id).confirmed_at is None

    page = client.get(f"/publish/{job_id}/confirm").text
    assert "shop（假账号）" in page and "@shop" in page  # 显示账号昵称
    assert '<option value="" disabled selected>请选择</option>' in page  # 可见范围没有默认值
    for option in ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"):
        assert f'value="{option}"' in page
    assert 'name="allow_comment" >' in page and 'name="allow_duet" >' in page  # 互动都不默认勾选
    assert 'name="allow_stitch" disabled>' in page  # 账号自己关掉的，置灰
    assert 'name="commercial" id="commercial" >' in page  # 披露开关默认关
    assert "By posting, you agree to TikTok's Music Usage Confirmation." in page
    assert "必须标注" in page and "/media/projects/p_0001/renders/render_v1.mp4" in page  # AI 标注、内容预览
    assert "平台还要处理几分钟" in page and "My picky cat finally drinks" in page


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ({"consent": "on"}, "请选择谁可以看这条视频"),
        ({"privacy_level": "FOLLOWER_OF_CREATOR", "consent": "on"}, "请选择谁可以看这条视频"),  # 不在这个账号的选项里
        ({"privacy_level": "SELF_ONLY"}, "要勾选同意声明"),
        ({"privacy_level": "SELF_ONLY", "consent": "on", "commercial": "on"}, "推广你自己的生意、第三方，还是两者都有"),
        ({"privacy_level": "SELF_ONLY", "consent": "on", "commercial": "on", "brand_content": "on"}, "不能设成仅自己可见"),
    ],
)
def test_l2_confirm_is_refused_until_the_choices_are_valid(client, config, l2, data, problem):
    response = client.post(f"/publish/{l2}/confirm-post", data={"title": "t", **data})
    assert response.status_code == 400 and problem in response.text
    assert job(client, l2).confirmed_at is None


def test_l2_confirm_records_choices_and_posts(client, config, l2):
    from app.tiktok import get_tiktok
    from app.worker import run_once

    response = client.post(
        f"/publish/{l2}/confirm-post",
        data={"title": " Edited by me ", "privacy_level": "SELF_ONLY", "allow_comment": "on", "allow_stitch": "on",
              "commercial": "on", "brand_organic": "on", "consent": "on", "send_now": "1"},
    )  # fmt: skip
    assert response.status_code == 303 and "平台还要处理几分钟" in message(response)
    row = job(client, l2)
    assert row.confirmed_at is not None and row.details["title"] == "Edited by me"
    assert row.details["options"] == {
        "privacy_level": "SELF_ONLY", "allow_comment": True, "allow_duet": False,
        "allow_stitch": False,  # 账号关掉的，勾了也不算
        "brand_organic": True, "brand_content": False,
        "is_aigc": True,  # 成片里有 AI 镜头，一定带上
    }  # fmt: skip
    assert client.get(f"/publish/{l2}/confirm").status_code == 303  # 确认过了，不能再进确认页

    engine = client.app.state.engine
    service.tick(engine, config)
    run_once(engine, config)
    (post,) = [p for p in get_tiktok(config).posts.values() if p["account"] == "shop" and p.get("title", "").startswith("Edited")]
    assert (post["privacy_level"], post["is_aigc"], post["brand_organic"]) == ("SELF_ONLY", True, True)
    service.tick(engine, config, datetime.now(timezone.utc) + timedelta(minutes=1))
    run_once(engine, config)
    assert job(client, l2).status == "published"


def test_l2_stops_when_creator_info_is_unavailable(client, config, l2, monkeypatch):
    from app.tiktok import TikTokError

    class Broken:
        def get_creator_info(self, account):
            raise TikTokError("这个账号今天不能再发了（spam_risk_too_many_posts）")

    monkeypatch.setattr(web_publish, "get_tiktok", lambda config: Broken())
    page = client.get(f"/publish/{l2}/confirm").text
    assert "现在不能发布" in page and "今天不能再发了" in page and 'id="post-form"' not in page
    response = client.post(f"/publish/{l2}/confirm-post", data={"privacy_level": "SELF_ONLY", "consent": "on"})
    assert response.status_code == 400 and job(client, l2).confirmed_at is None


# ── 真客户端的授权流程 ──


@pytest.fixture
def official(root):
    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"]["tiktok"] = "official"
    data["publish"]["accounts"] = [{"name": "shop", "level": "L0"}]
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    (root / ".env").write_text("TIKTOK_CLIENT_KEY=ck-test\nTIKTOK_CLIENT_SECRET=cs-test-not-real\n", encoding="utf-8")
    config = load_config(root=root)
    app = create_app(config)
    with TestClient(app, base_url="http://127.0.0.1:8000", follow_redirects=False) as client:
        yield client, config
    app.state.engine.dispose()


def test_connect_redirects_to_tiktok_and_callback_stores_tokens(official, monkeypatch):
    client, config = official
    response = client.post("/publish/tiktok/connect", data={"account": "shop", "direct": "1"})
    url = urlsplit(response.headers["location"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://www.tiktok.com/v2/auth/authorize/"
    assert query["client_key"] == "ck-test" and query["scope"] == "user.info.basic,video.upload,video.publish"
    assert query["redirect_uri"] == "http://127.0.0.1:8000/publish/tiktok/callback/"
    assert query["code_challenge_method"] == "S256" and len(query["code_challenge"]) == 64
    assert "cs-test-not-real" not in response.headers["location"]

    seen = {}

    def fake_exchange(http, **kwargs):
        seen.update(kwargs)
        now = datetime.now(timezone.utc)
        return TokenSet(access_token="act.x", refresh_token="rft.x", open_id="o1", scope="user.info.basic,video.upload",
                        expires_at=now + timedelta(hours=2), refresh_expires_at=now + timedelta(days=180))  # fmt: skip

    monkeypatch.setattr(oauth, "exchange_code", fake_exchange)
    # state 对不上：拒绝，也不去换令牌
    wrong = client.get("/publish/tiktok/callback/?code=abc&state=forged")
    assert "对不上或已经过期" in message(wrong) and seen == {}

    done = client.get(f"/publish/tiktok/callback/?code=abc&state={query['state']}")
    assert "shop 已连接" in message(done) and "video.upload" in message(done)
    assert seen["code"] == "abc" and seen["redirect_uri"] == query["redirect_uri"] and seen["client_secret"] == "cs-test-not-real"
    assert len(seen["code_verifier"]) >= 43
    stored = TokenStore(config.data_dir).get("shop")
    assert stored.access_token == "act.x" and not stored.fake
    assert service.max_level(config, "shop") == "L1"  # 用户只同意了草稿箱的权限
    assert "对不上或已经过期" in message(client.get(f"/publish/tiktok/callback/?code=abc&state={query['state']}"))  # state 只能用一次

    page = client.get("/settings").text
    assert "已连接" in page and "act.x" not in page and "rft.x" not in page and "cs-test-not-real" not in page


def test_denied_authorization_and_non_loopback_host(official):
    client, config = official
    response = client.post("/publish/tiktok/connect", data={"account": "shop"})
    state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    denied = client.get(f"/publish/tiktok/callback/?error=access_denied&error_description=User%20denied&state={state}")
    assert "没有连接成功：User denied" in message(denied)
    assert TokenStore(config.data_dir).get("shop") is None

    remote = client.post("/publish/tiktok/connect", data={"account": "shop"}, headers={"host": "192.168.1.5:8000"})
    assert remote.status_code == 400
    assert "error=" in client.post("/publish/tiktok/connect", data={"account": "nobody"}).headers["location"]
