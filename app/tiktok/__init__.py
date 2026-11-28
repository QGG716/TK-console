"""TikTok 官方接口客户端。用哪个实现由 config/settings.yaml 的 adapters.tiktok 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import (
    AffiliateCreator,
    CreatorPostInfo,
    InviteQuota,
    PostCapReached,
    PostOptions,
    PublishResult,
    QuotaExceeded,
    RateLimited,
    TikTokClient,
    TikTokError,
    TokenExpired,
)

__all__ = [
    "AffiliateCreator",
    "CreatorPostInfo",
    "InviteQuota",
    "PostCapReached",
    "PostOptions",
    "PublishResult",
    "QuotaExceeded",
    "RateLimited",
    "TikTokClient",
    "TikTokError",
    "TokenExpired",
    "get_tiktok",
]


_fake: TikTokClient | None = None


def get_tiktok(config: AppConfig) -> TikTokClient:
    global _fake
    impl = config.settings.adapters.tiktok
    if impl == "fake":
        from .fake import FakeTikTok

        # 假客户端的状态在内存里，同一个进程里要始终是同一个对象（推送和之后的轮询才对得上）
        if _fake is None:
            _fake = FakeTikTok()
        return _fake
    if impl == "official":
        from .official import OfficialTikTok
        from .tokens import TokenStore

        secrets = config.secrets  # 配置校验已保证两项都填了
        return OfficialTikTok(
            client_key=secrets.tiktok_client_key.get_secret_value(),
            client_secret=secrets.tiktok_client_secret.get_secret_value(),
            tokens=TokenStore(config.data_dir),
        )
    raise NotImplementedError(f"adapters.tiktok: {impl} 还没有实现")
