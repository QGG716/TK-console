"""TikTok 账号的 OAuth 授权（Login Kit for Desktop）。

操作台跑在这台电脑上，用的是桌面应用的授权方式：回调地址是本机的 http://127.0.0.1:端口/...，
并且必须带 PKCE。TikTok 的 PKCE 与通常的不同：code_challenge 是 code_verifier 的 SHA256 的十六进制写法。
接口以 2026-11-28 核对的官方文档为准：
- 授权页 https://www.tiktok.com/v2/auth/authorize/
- 令牌接口 https://open.tiktokapis.com/v2/oauth/token/（表单编码；换令牌和刷新令牌都是它）
"""

from __future__ import annotations

import hashlib
import secrets
import string
from urllib.parse import urlencode

import httpx

from .base import TikTokError, TokenExpired
from .tokens import TokenSet

AUTHORIZE_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
CALLBACK_PATH = "/publish/tiktok/callback/"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")

_VERIFIER_CHARS = string.ascii_letters + string.digits + "-._~"


def make_state() -> str:
    return secrets.token_urlsafe(24)


def make_pkce() -> tuple[str, str]:
    """返回 (code_verifier, code_challenge)。"""
    verifier = "".join(secrets.choice(_VERIFIER_CHARS) for _ in range(64))
    return verifier, hashlib.sha256(verifier.encode("ascii")).hexdigest()


def authorize_url(*, client_key: str, redirect_uri: str, scopes: list[str], state: str, code_challenge: str) -> str:
    query = {
        "client_key": client_key,
        "response_type": "code",
        "scope": ",".join(scopes),
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTHORIZE_URL}?{urlencode(query)}"


def _token_request(http: httpx.Client, form: dict[str, str]) -> TokenSet:
    try:
        response = http.post(TOKEN_URL, data=form, headers={"Cache-Control": "no-cache"})
    except httpx.HTTPError as exc:
        raise TikTokError("连不上 TikTok 的授权接口，请检查网络") from exc
    try:
        data = response.json()
    except ValueError as exc:
        raise TikTokError(f"授权接口返回了看不懂的内容（HTTP {response.status_code}）") from exc
    if "access_token" not in data:
        # 失败时返回 {"error": ..., "error_description": ..., "log_id": ...}
        code = data.get("error", "")
        text = data.get("error_description") or code or f"HTTP {response.status_code}"
        if code == "invalid_grant":
            raise TokenExpired(f"授权已失效，需要重新连接账号：{text}")
        raise TikTokError(f"授权没成功：{text}")
    return TokenSet.from_response(data)


def exchange_code(
    http: httpx.Client, *, client_key: str, client_secret: str, code: str, redirect_uri: str, code_verifier: str
) -> TokenSet:
    """用授权码换访问令牌和刷新令牌。"""
    return _token_request(
        http,
        {
            "client_key": client_key,
            "client_secret": client_secret,
            "code": code,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        },
    )


def refresh(http: httpx.Client, *, client_key: str, client_secret: str, refresh_token: str) -> TokenSet:
    """刷新访问令牌。返回的刷新令牌是新的，旧的随即作废，调用方必须把返回的这一对存起来。"""
    return _token_request(
        http,
        {
            "client_key": client_key,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
    )
