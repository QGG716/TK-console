"""TikTok 官方接口客户端。用哪个实现由 config/settings.yaml 的 adapters.tiktok 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import (
    AffiliateCreator,
    InviteQuota,
    PublishResult,
    QuotaExceeded,
    RateLimited,
    TikTokClient,
    TikTokError,
    TokenExpired,
)

__all__ = [
    "AffiliateCreator",
    "InviteQuota",
    "PublishResult",
    "QuotaExceeded",
    "RateLimited",
    "TikTokClient",
    "TikTokError",
    "TokenExpired",
    "get_tiktok",
]


def get_tiktok(config: AppConfig) -> TikTokClient:
    impl = config.settings.adapters.tiktok
    if impl == "fake":
        from .fake import FakeTikTok

        return FakeTikTok()
    raise NotImplementedError(f"adapters.tiktok: {impl} 要到 M4 才实现，现在请用 fake")
