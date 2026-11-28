"""TikTok 官方接口客户端：用真的 httpx、把网络层换成本地假的，核对发出的请求和各种返回的处理。"""

from __future__ import annotations

import hashlib
import json
import stat
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.tiktok import PostCapReached, PostOptions, RateLimited, TikTokError, TokenExpired, get_tiktok
from app.tiktok import oauth
from app.tiktok.official import CHUNK_SIZE, MB, OfficialTikTok, plan_chunks
from app.tiktok.tokens import TokenSet, TokenStore

NOW = datetime.now(timezone.utc)


def tokens(**update) -> TokenSet:
    base = TokenSet(
        access_token="act.current",
        refresh_token="rft.current",
        open_id="open-1",
        scope="user.info.basic,video.upload",
        expires_at=NOW + timedelta(hours=1),
        refresh_expires_at=NOW + timedelta(days=100),
    )
    return base.model_copy(update=update)


def ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "error": {"code": "ok", "message": "", "log_id": "x"}})


def err(status: int, code: str, message: str = "") -> httpx.Response:
    return httpx.Response(status, json={"data": {}, "error": {"code": code, "message": message, "log_id": "x"}})


class Server:
    """一个假的 TikTok：按顺序记下收到的请求，回答由测试指定。"""

    def __init__(self, answers):
        self.requests: list[httpx.Request] = []
        self._answers = answers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._answers(request, len(self.requests))
        return answer

    def bodies(self, path: str) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path == path]


def client(tmp_path, answers, stored: TokenSet | None = None) -> tuple[OfficialTikTok, Server, TokenStore]:
    store = TokenStore(tmp_path)
    if stored is not None:
        store.put("shop", stored)
    server = Server(answers)
    tiktok = OfficialTikTok(
        client_key="ck", client_secret="cs", tokens=store, http=httpx.Client(transport=httpx.MockTransport(server))
    )
    return tiktok, server, store


# ── 分片 ──


def test_plan_chunks_follows_the_official_rules():
    assert plan_chunks(4 * MB) == (4 * MB, 1)  # 不到 5 MB 必须整个传
    assert plan_chunks(64 * MB) == (64 * MB, 1)
    size = 64 * MB + 1
    assert plan_chunks(size) == (CHUNK_SIZE, 2)  # 超过 64 MB 必须分片；片数是向下取整
    size = 50_000_123 * 4
    chunk, count = plan_chunks(size)
    assert count == size // chunk and 5 * MB <= chunk <= 64 * MB
    assert size - (count - 1) * chunk <= 128 * MB  # 最后一片带上余数，仍在允许范围内
    with pytest.raises(TikTokError):
        plan_chunks(0)


# ── 推到收件箱 ──


def test_upload_to_inbox_inits_then_puts_the_file(tmp_path):
    video = tmp_path / "final.mp4"
    video.write_bytes(b"v" * 1000)

    def answers(request, n):
        if request.url.path == "/v2/post/publish/inbox/video/init/":
            return ok({"publish_id": "v_inbox_file~v2.1", "upload_url": "https://open-upload.tiktokapis.com/video/?upload_id=1&upload_token=t"})
        return httpx.Response(201)

    tiktok, server, _store = client(tmp_path, answers, tokens())
    result = tiktok.upload_to_inbox("shop", video)

    assert (result.remote_id, result.status) == ("v_inbox_file~v2.1", "processing")
    init, put = server.requests
    assert (init.method, str(init.url)) == ("POST", "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/")
    assert init.headers["authorization"] == "Bearer act.current"
    assert init.headers["content-type"] == "application/json; charset=UTF-8"
    assert json.loads(init.content) == {
        "source_info": {"source": "FILE_UPLOAD", "video_size": 1000, "chunk_size": 1000, "total_chunk_count": 1}
    }
    assert (put.method, str(put.url)) == ("PUT", "https://open-upload.tiktokapis.com/video/?upload_id=1&upload_token=t")
    assert put.headers["content-range"] == "bytes 0-999/1000" and put.headers["content-length"] == "1000"
    assert put.headers["content-type"] == "video/mp4" and put.content == b"v" * 1000
    assert "authorization" not in put.headers  # 上传地址自带凭证，不把令牌发给它


def test_large_files_are_sent_in_sequential_chunks(tmp_path, monkeypatch):
    from app.tiktok import official

    monkeypatch.setattr(official, "SINGLE_UPLOAD_MAX", 100)
    monkeypatch.setattr(official, "CHUNK_SIZE", 40)
    video = tmp_path / "final.mov"
    video.write_bytes(bytes(range(256))[:130])  # 130 字节，按 40 一片：3 片，最后一片 50

    def answers(request, n):
        if request.method == "POST":
            return ok({"publish_id": "p1", "upload_url": "https://upload.example/video/?u=1"})
        return httpx.Response(201 if request.headers["content-range"].startswith("bytes 80-") else 206)

    tiktok, server, _store = client(tmp_path, answers, tokens())
    tiktok.upload_to_inbox("shop", video)

    assert server.bodies("/v2/post/publish/inbox/video/init/")[0]["source_info"] == {
        "source": "FILE_UPLOAD", "video_size": 130, "chunk_size": 40, "total_chunk_count": 3,
    }  # fmt: skip
    puts = [r for r in server.requests if r.method == "PUT"]
    assert [r.headers["content-range"] for r in puts] == ["bytes 0-39/130", "bytes 40-79/130", "bytes 80-129/130"]
    assert b"".join(r.content for r in puts) == video.read_bytes()
    assert {r.headers["content-type"] for r in puts} == {"video/quicktime"}


def test_failed_chunk_is_reported(tmp_path):
    video = tmp_path / "final.mp4"
    video.write_bytes(b"v" * 10)
    tiktok, _server, _store = client(
        tmp_path,
        lambda request, n: ok({"publish_id": "p", "upload_url": "https://u.example/x"}) if request.method == "POST" else httpx.Response(403),
        tokens(),
    )
    with pytest.raises(TikTokError, match="第 1/1 片失败（HTTP 403）"):
        tiktok.upload_to_inbox("shop", video)
    with pytest.raises(TikTokError, match="找不到要发的成片"):
        tiktok.upload_to_inbox("shop", tmp_path / "missing.mp4")


# ── Direct Post ──


def test_direct_post_sends_the_users_choices(tmp_path):
    video = tmp_path / "final.mp4"
    video.write_bytes(b"v" * 10)

    def answers(request, n):
        if request.url.path.endswith("/creator_info/query/"):
            return ok({"creator_username": "petshop", "creator_nickname": "Pet Shop", "stitch_disabled": True,
                       "privacy_level_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"], "max_video_post_duration_sec": 300})  # fmt: skip
        if request.method == "POST":
            return ok({"publish_id": "v_pub_file~v2-1.9", "upload_url": "https://u.example/x"})
        return httpx.Response(201)

    tiktok, server, _store = client(tmp_path, answers, tokens(scope="video.publish"))
    info = tiktok.get_creator_info("shop")
    assert (info.nickname, info.privacy_level_options, info.stitch_disabled, info.comment_disabled) == (
        "Pet Shop", ["PUBLIC_TO_EVERYONE", "SELF_ONLY"], True, False,
    )  # fmt: skip
    assert info.max_video_post_duration_sec == 300

    options = PostOptions(privacy_level="SELF_ONLY", allow_comment=True, brand_organic=True, is_aigc=True)
    result = tiktok.direct_post("shop", video, title="my cat #cats", options=options)
    assert result.remote_id == "v_pub_file~v2-1.9"
    (body,) = server.bodies("/v2/post/publish/video/init/")
    assert body["post_info"] == {
        "title": "my cat #cats", "privacy_level": "SELF_ONLY",
        "disable_comment": False, "disable_duet": True, "disable_stitch": True,
        "brand_content_toggle": False, "brand_organic_toggle": True, "is_aigc": True,
    }  # fmt: skip
    assert body["source_info"]["source"] == "FILE_UPLOAD"


# ── 状态 ──


@pytest.mark.parametrize(
    ("data", "status", "detail"),
    [
        ({"status": "PROCESSING_UPLOAD"}, "processing", ""),
        ({"status": "SEND_TO_USER_INBOX"}, "inbox", ""),
        ({"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [7391]}, "published", "post_id 7391"),
        ({"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": []}, "published", ""),
        ({"status": "FAILED", "fail_reason": "file_format_check_failed"}, "failed", "file_format_check_failed"),
    ],
)
def test_publish_status_is_mapped(tmp_path, data, status, detail):
    tiktok, server, _store = client(tmp_path, lambda request, n: ok(data), tokens())
    result = tiktok.get_publish_status("shop", "p1")
    assert (result.status, result.detail, result.remote_id) == (status, detail, "p1")
    assert server.bodies("/v2/post/publish/status/fetch/") == [{"publish_id": "p1"}]


def test_unknown_status_is_an_error_not_a_guess(tmp_path):
    tiktok, _server, _store = client(tmp_path, lambda request, n: ok({"status": "SOMETHING_NEW"}), tokens())
    with pytest.raises(TikTokError, match="不认识的发布状态"):
        tiktok.get_publish_status("shop", "p1")


# ── 错误 ──


@pytest.mark.parametrize(
    ("response", "exception", "text"),
    [
        (err(429, "rate_limit_exceeded"), RateLimited, "限流"),
        (err(403, "spam_risk_too_many_pending_share"), PostCapReached, "最多 5 条待处理"),
        (err(403, "spam_risk_too_many_posts"), PostCapReached, "上限到了"),
        (err(401, "scope_not_authorized"), TikTokError, "重新连接账号"),
        (err(403, "unaudited_client_can_only_post_to_private_accounts"), TikTokError, "还没过审"),
        (err(400, "invalid_param", "chunk_size is too small"), TikTokError, "chunk_size is too small（invalid_param）"),
        (httpx.Response(502, text="bad gateway"), TikTokError, "http_502"),
    ],
)
def test_api_errors_become_typed_errors(tmp_path, response, exception, text):
    tiktok, _server, _store = client(tmp_path, lambda request, n: response, tokens())
    with pytest.raises(exception, match=text) as caught:
        tiktok.get_publish_status("shop", "p1")
    assert type(caught.value) is exception
    assert "act.current" not in str(caught.value)


def test_network_failure_is_reported_plainly(tmp_path):
    def answers(request, n):
        raise httpx.ConnectError("no route")

    tiktok, _server, _store = client(tmp_path, answers, tokens())
    with pytest.raises(TikTokError, match="连不上 TikTok 的接口"):
        tiktok.get_publish_status("shop", "p1")


# ── 令牌 ──


def refreshed() -> httpx.Response:
    return httpx.Response(200, json={
        "access_token": "act.new", "refresh_token": "rft.new", "expires_in": 7200, "refresh_expires_in": 15552000,
        "open_id": "open-1", "scope": "user.info.basic,video.upload", "token_type": "Bearer",
    })  # fmt: skip


def test_expiring_token_is_refreshed_first_and_the_new_pair_is_saved(tmp_path):
    def answers(request, n):
        if request.url.path == "/v2/oauth/token/":
            return refreshed()
        return ok({"status": "PROCESSING_UPLOAD"})

    tiktok, server, store = client(tmp_path, answers, tokens(expires_at=NOW + timedelta(minutes=2)))
    tiktok.get_publish_status("shop", "p1")

    refresh, call = server.requests
    assert str(refresh.url) == "https://open.tiktokapis.com/v2/oauth/token/"
    assert refresh.headers["content-type"] == "application/x-www-form-urlencoded"
    form = {k: v[0] for k, v in parse_qs(refresh.content.decode()).items()}
    assert form == {"client_key": "ck", "client_secret": "cs", "grant_type": "refresh_token", "refresh_token": "rft.current"}
    assert call.headers["authorization"] == "Bearer act.new"
    saved = store.get("shop")
    assert (saved.access_token, saved.refresh_token) == ("act.new", "rft.new")  # 刷新令牌换了，旧的不能再用
    assert timedelta(hours=1, minutes=55) < saved.expires_at - datetime.now(timezone.utc) <= timedelta(hours=2)
    assert timedelta(days=179) < saved.refresh_expires_at - datetime.now(timezone.utc) <= timedelta(days=180)


def test_token_rejected_by_the_api_is_refreshed_once_then_retried(tmp_path):
    def answers(request, n):
        if request.url.path == "/v2/oauth/token/":
            return refreshed()
        if request.headers["authorization"] == "Bearer act.current":
            return err(401, "access_token_invalid")
        return ok({"status": "SEND_TO_USER_INBOX"})

    tiktok, server, store = client(tmp_path, answers, tokens())
    assert tiktok.get_publish_status("shop", "p1").status == "inbox"
    assert [r.url.path for r in server.requests] == ["/v2/post/publish/status/fetch/", "/v2/oauth/token/", "/v2/post/publish/status/fetch/"]
    assert store.get("shop").access_token == "act.new"


def test_token_expired_when_refresh_cannot_help(tmp_path):
    # 刷新之后还是被拒
    def always_invalid(request, n):
        return refreshed() if request.url.path == "/v2/oauth/token/" else err(401, "access_token_invalid")

    tiktok, _server, _store = client(tmp_path, always_invalid, tokens())
    with pytest.raises(TokenExpired, match="重新连接"):
        tiktok.get_publish_status("shop", "p1")

    # 刷新令牌本身失效
    def refresh_fails(request, n):
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Refresh token is invalid or expired."})

    tiktok, _server, _store = client(tmp_path / "b", refresh_fails, tokens(expires_at=NOW - timedelta(minutes=1)))
    with pytest.raises(TokenExpired, match="需要重新连接账号"):
        tiktok.get_publish_status("shop", "p1")

    # 刷新令牌过了有效期：不用发请求就知道
    tiktok, server, _store = client(tmp_path / "c", refresh_fails, tokens(expires_at=NOW - timedelta(1), refresh_expires_at=NOW - timedelta(1)))
    with pytest.raises(TokenExpired, match="授权过期了"):
        tiktok.get_publish_status("shop", "p1")
    assert server.requests == []

    # 没连接过，或者只有假授权
    tiktok, _server, _store = client(tmp_path / "d", refresh_fails, None)
    with pytest.raises(TokenExpired, match="还没有连接 TikTok"):
        tiktok.get_creator_info("shop")
    tiktok, _server, _store = client(tmp_path / "e", refresh_fails, tokens(fake=True))
    with pytest.raises(TokenExpired, match="还没有连接 TikTok"):
        tiktok.get_publish_status("shop", "p1")


def test_token_file_is_private_and_survives_reload(tmp_path):
    store = TokenStore(tmp_path)
    assert store.get("shop") is None and store.accounts() == []
    store.put("shop", tokens())
    store.put("other", tokens(access_token="act.other"))
    path = tmp_path / "tiktok_tokens.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    again = TokenStore(tmp_path)
    assert again.accounts() == ["other", "shop"] and again.get("shop") == tokens()
    assert again.get("shop").scopes == {"user.info.basic", "video.upload"}
    again.delete("other")
    assert TokenStore(tmp_path).accounts() == ["shop"]


# ── 授权 ──


def test_authorize_url_and_pkce_follow_the_desktop_login_kit():
    verifier, challenge = oauth.make_pkce()
    assert 43 <= len(verifier) <= 128 and all(c.isalnum() or c in "-._~" for c in verifier)
    assert challenge == hashlib.sha256(verifier.encode()).hexdigest()  # TikTok 要十六进制，不是通常的 base64url
    assert oauth.make_pkce()[0] != verifier and oauth.make_state() != oauth.make_state()

    url = oauth.authorize_url(
        client_key="ck", redirect_uri="http://127.0.0.1:8000/publish/tiktok/callback/",
        scopes=["user.info.basic", "video.upload"], state="s1", code_challenge=challenge,
    )  # fmt: skip
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://www.tiktok.com/v2/auth/authorize/"
    assert {k: v[0] for k, v in parse_qs(parts.query).items()} == {
        "client_key": "ck", "response_type": "code", "scope": "user.info.basic,video.upload",
        "redirect_uri": "http://127.0.0.1:8000/publish/tiktok/callback/", "state": "s1",
        "code_challenge": challenge, "code_challenge_method": "S256",
    }  # fmt: skip


def test_exchange_code_posts_the_form_and_reports_errors():
    seen = []

    def answers(request):
        seen.append(request)
        if b"code=good" in request.content:
            return refreshed()
        return httpx.Response(400, json={"error": "invalid_request", "error_description": "Redirect_uri is not matched with the uri when requesting code."})

    http = httpx.Client(transport=httpx.MockTransport(answers))
    args = {"client_key": "ck", "client_secret": "cs", "redirect_uri": "http://127.0.0.1:8000/publish/tiktok/callback/", "code_verifier": "v" * 64}
    got = oauth.exchange_code(http, code="good", **args)
    assert (got.access_token, got.open_id, got.scopes) == ("act.new", "open-1", {"user.info.basic", "video.upload"})
    form = {k: v[0] for k, v in parse_qs(seen[0].content.decode()).items()}
    assert form == {"client_key": "ck", "client_secret": "cs", "code": "good", "grant_type": "authorization_code",
                    "redirect_uri": args["redirect_uri"], "code_verifier": "v" * 64}  # fmt: skip
    with pytest.raises(TikTokError, match="Redirect_uri is not matched"):
        oauth.exchange_code(http, code="bad", **args)


# ── 还没接的 ──


def test_shoppable_posting_says_it_is_not_connected(tmp_path):
    tiktok, server, _store = client(tmp_path, lambda request, n: ok({}), tokens())
    with pytest.raises(TikTokError, match="带货直发（L3）还没有接"):
        tiktok.post_shoppable("shop", tmp_path / "x.mp4", title="t", product_id="1", is_aigc=False)
    assert server.requests == []


def test_config_selects_the_official_client(root):
    import yaml

    from app.config import load_config

    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"]["tiktok"] = "official"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    (root / ".env").write_text("TIKTOK_CLIENT_KEY=test-key\nTIKTOK_CLIENT_SECRET=test-secret\n", encoding="utf-8")
    assert isinstance(get_tiktok(load_config(root=root)), OfficialTikTok)
