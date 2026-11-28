"""视频链接的整理：去重用的规范形式，以及从 TikTok 链接里读出作者和视频编号。只处理字符串，不联网。"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_VIDEO_PATH = re.compile(r"^/@(?P<handle>[^/]+)/video/(?P<id>\d+)")


def normalize_url(url: str) -> str:
    """同一条视频的链接整理成同一个写法：去掉查询参数、片段和结尾的斜杠，域名小写。"""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return url.strip()
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))


def parse_video_url(url: str) -> tuple[str | None, str | None]:
    """从形如 https://www.tiktok.com/@handle/video/123 的链接里读出 (作者, 视频编号)；读不出的给 None。"""
    match = _VIDEO_PATH.match(urlsplit(url.strip()).path)
    if not match:
        return None, None
    return match["handle"], match["id"]


def profile_url(video_url: str, handle: str) -> str | None:
    """作者主页：和视频链接同一个站点下的 /@handle。"""
    parts = urlsplit(video_url.strip())
    if not parts.scheme or not parts.netloc:
        return None
    return urlunsplit((parts.scheme, parts.netloc, f"/@{handle.lstrip('@')}", "", ""))
