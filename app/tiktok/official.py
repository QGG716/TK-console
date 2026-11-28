"""TikTok 官方接口的真实现：Content Posting API（开发者平台）。

只调官方接口，不做任何浏览器或 App 的模拟。以 2026-11-28 核对的官方文档为准：
- 推到收件箱（L1）：POST /v2/post/publish/inbox/video/init/，scope video.upload
- Direct Post（L2）：POST /v2/post/publish/video/init/，scope video.publish；发之前先查 creator_info
- 查账号信息：POST /v2/post/publish/creator_info/query/
- 查发布状态：POST /v2/post/publish/status/fetch/
- 传文件：PUT 到 init 返回的 upload_url，按 Content-Range 分片，顺序上传

没做的：
- 带货直发（L3）走的是 TikTok Shop Partner Center 的接口，应用权限没有获批，也还没核实账号能否授权，这里直接报错。
- 联盟建连的四个方法是 M5 的内容。

沙盒和正式环境用的是同一套接口，区别只在应用的 client key。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx

from . import oauth
from .base import (
    AffiliateCreator,
    CreatorPostInfo,
    InviteQuota,
    PostCapReached,
    PostOptions,
    PublishResult,
    RateLimited,
    TikTokClient,
    TikTokError,
    TokenExpired,
)
from .tokens import TokenSet, TokenStore

log = logging.getLogger("tiktok")

API_BASE = "https://open.tiktokapis.com"
MB = 1024 * 1024
SINGLE_UPLOAD_MAX = 64 * MB  # 不超过它就整个文件一次传完
CHUNK_SIZE = 32 * MB  # 更大的文件按它分片；最后一片带上余数，不会超过官方允许的 128 MB

_MIME = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}

# 官方的 error.code → 给使用者看的话
_MESSAGES = {
    "scope_not_authorized": "这个账号的授权里没有需要的权限，请在设置页重新连接账号并勾上对应的权限",
    "spam_risk_user_banned_from_posting": "这个账号被平台禁止发布",
    "reached_active_user_cap": "这个应用今天能发布的账号数到上限了",
    "unaudited_client_can_only_post_to_private_accounts": "应用还没过审：只能发到设为私密的账号，而且只能选“仅自己可见”",
    "privacy_level_option_mismatch": "选的可见范围不在这个账号允许的选项里",
    "invalid_publish_id": "平台查不到这条发布任务",
}
_STATUS = {
    "PROCESSING_UPLOAD": "processing",
    "PROCESSING_DOWNLOAD": "processing",
    "SEND_TO_USER_INBOX": "inbox",
    "PUBLISH_COMPLETE": "published",
    "FAILED": "failed",
}


def plan_chunks(size: int) -> tuple[int, int]:
    """按官方的分片规则算 (chunk_size, total_chunk_count)。

    规则：每片 5–64 MB，最后一片可以更大（到 128 MB）以带上余数；不到 5 MB 的必须整个传；
    total_chunk_count 等于 video_size 除以 chunk_size 向下取整。
    """
    if size <= 0:
        raise TikTokError("视频文件是空的")
    if size <= SINGLE_UPLOAD_MAX:
        return size, 1
    return CHUNK_SIZE, size // CHUNK_SIZE


class OfficialTikTok(TikTokClient):
    def __init__(
        self, *, client_key: str, client_secret: str, tokens: TokenStore, http: httpx.Client | None = None
    ) -> None:
        self._client_key = client_key
        self._client_secret = client_secret
        self._tokens = tokens
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0, write=300.0))

    # ── 令牌 ──

    def _refresh(self, account: str, current: TokenSet) -> TokenSet:
        if current.refresh_expired():
            raise TokenExpired(f"账号 {account} 的授权过期了，请在设置页重新连接")
        fresh = oauth.refresh(
            self._http,
            client_key=self._client_key,
            client_secret=self._client_secret,
            refresh_token=current.refresh_token,
        )
        if not fresh.open_id:
            fresh = fresh.model_copy(update={"open_id": current.open_id})
        if not fresh.scope:
            fresh = fresh.model_copy(update={"scope": current.scope})
        self._tokens.put(account, fresh)  # 刷新令牌每次都换，必须马上存
        log.info("刷新了账号 %s 的访问令牌", account)
        return fresh

    def _token(self, account: str) -> TokenSet:
        tokens = self._tokens.get(account)
        if tokens is None or tokens.fake:
            raise TokenExpired(f"账号 {account} 还没有连接 TikTok，请先在设置页连接")
        return self._refresh(account, tokens) if tokens.expired() else tokens

    # ── 调接口 ──

    def _call(self, account: str, path: str, body: dict[str, Any] | None = None, *, retried: bool = False) -> dict:
        tokens = self._token(account)
        try:
            response = self._http.post(
                f"{API_BASE}{path}",
                json=body or {},
                headers={
                    "Authorization": f"Bearer {tokens.access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
            )
        except httpx.HTTPError as exc:
            raise TikTokError("连不上 TikTok 的接口，请检查网络") from exc
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        error = payload.get("error") or {}
        code = error.get("code") or ("ok" if response.is_success else f"http_{response.status_code}")
        if code == "ok":
            return payload.get("data") or {}

        if code == "access_token_invalid":
            if retried:
                raise TokenExpired(f"账号 {account} 的访问令牌无效，请在设置页重新连接")
            self._refresh(account, tokens)  # 令牌可能提前失效了：刷新一次再试
            return self._call(account, path, body, retried=True)
        if code == "rate_limit_exceeded" or response.status_code == 429:
            raise RateLimited("TikTok 接口限流了，稍后会自动再试")
        if code in ("spam_risk_too_many_pending_share", "spam_risk_too_many_posts"):
            raise PostCapReached("平台对这个账号的发布数量上限到了（收件箱里 24 小时内最多 5 条待处理），稍后会自动再试")
        text = _MESSAGES.get(code) or error.get("message") or code
        raise TikTokError(f"{text}（{code}）")

    def _send_file(self, upload_url: str, video_path: Path, size: int, chunk_size: int, count: int) -> None:
        mime = _MIME.get(video_path.suffix.lower(), "video/mp4")
        with video_path.open("rb") as handle:
            for index in range(count):
                first = index * chunk_size
                last = size - 1 if index == count - 1 else first + chunk_size - 1
                chunk = handle.read(last - first + 1)
                try:
                    response = self._http.put(
                        upload_url,
                        content=chunk,
                        headers={
                            "Content-Type": mime,
                            "Content-Length": str(len(chunk)),
                            "Content-Range": f"bytes {first}-{last}/{size}",
                        },
                    )
                except httpx.HTTPError as exc:
                    raise TikTokError("上传视频时网络出了问题") from exc
                expected = 201 if index == count - 1 else 206
                if response.status_code != expected:
                    raise TikTokError(f"上传视频第 {index + 1}/{count} 片失败（HTTP {response.status_code}）")

    def _init_and_upload(self, account: str, path: str, video_path: Path, post_info: dict | None) -> PublishResult:
        if not video_path.is_file():
            raise TikTokError(f"找不到要发的成片 {video_path.name}")
        size = video_path.stat().st_size
        chunk_size, count = plan_chunks(size)
        body: dict[str, Any] = {
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": chunk_size,
                "total_chunk_count": count,
            }
        }
        if post_info is not None:
            body = {"post_info": post_info, **body}
        data = self._call(account, path, body)
        publish_id, upload_url = data.get("publish_id"), data.get("upload_url")
        if not publish_id or not upload_url:
            raise TikTokError("TikTok 没有返回上传地址")
        self._send_file(upload_url, video_path, size, chunk_size, count)
        return PublishResult(remote_id=publish_id, status="processing")

    # ── 发布 ──

    def upload_to_inbox(self, account: str, video_path: Path) -> PublishResult:
        return self._init_and_upload(account, "/v2/post/publish/inbox/video/init/", video_path, None)

    def get_creator_info(self, account: str) -> CreatorPostInfo:
        data = self._call(account, "/v2/post/publish/creator_info/query/")
        return CreatorPostInfo(
            username=data.get("creator_username", ""),
            nickname=data.get("creator_nickname", ""),
            privacy_level_options=list(data.get("privacy_level_options") or []),
            comment_disabled=bool(data.get("comment_disabled")),
            duet_disabled=bool(data.get("duet_disabled")),
            stitch_disabled=bool(data.get("stitch_disabled")),
            max_video_post_duration_sec=data.get("max_video_post_duration_sec"),
        )

    def direct_post(self, account: str, video_path: Path, *, title: str, options: PostOptions) -> PublishResult:
        post_info = {
            "title": title,
            "privacy_level": options.privacy_level,
            "disable_comment": not options.allow_comment,
            "disable_duet": not options.allow_duet,
            "disable_stitch": not options.allow_stitch,
            "brand_content_toggle": options.brand_content,
            "brand_organic_toggle": options.brand_organic,
            "is_aigc": options.is_aigc,
        }
        return self._init_and_upload(account, "/v2/post/publish/video/init/", video_path, post_info)

    def post_shoppable(
        self, account: str, video_path: Path, *, title: str, product_id: str, is_aigc: bool
    ) -> PublishResult:
        raise TikTokError(
            "带货直发（L3）还没有接：它走 TikTok Shop Partner Center 的接口，应用权限没有获批，"
            "也还没核实店铺的官方账号能否授权。请把这个账号的级别调回 L1 或 L0"
        )

    def get_publish_status(self, account: str, remote_id: str) -> PublishResult:
        data = self._call(account, "/v2/post/publish/status/fetch/", {"publish_id": remote_id})
        raw = data.get("status", "")
        status = _STATUS.get(raw)
        if status is None:
            raise TikTokError(f"平台返回了不认识的发布状态 {raw!r}")
        detail = data.get("fail_reason") or ""
        post_ids = data.get("publicaly_available_post_id") or []  # 官方字段名就是这么拼的
        if post_ids:
            detail = f"post_id {post_ids[0]}"
        return PublishResult(remote_id=remote_id, status=status, detail=str(detail))

    # ── 联盟建连（M5）──

    def search_affiliate_creator(self, handle: str) -> AffiliateCreator | None:
        raise NotImplementedError("联盟达人接口要到 M5 才实现")

    def get_invite_quota(self) -> InviteQuota:
        raise NotImplementedError("联盟达人接口要到 M5 才实现")

    def generate_collab_link(
        self, creator_id: str, *, product_id: str, commission_rate: float, with_sample: bool
    ) -> str:
        raise NotImplementedError("联盟达人接口要到 M5 才实现")

    def send_message(self, creator_id: str, body: str) -> str:
        raise NotImplementedError("联盟达人接口要到 M5 才实现")
