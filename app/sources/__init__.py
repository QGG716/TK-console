"""候选视频数据适配。用哪个实现由 config/settings.yaml 的 adapters.sources 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import CreatorInfo, VideoCandidate, VideoSource

__all__ = ["CreatorInfo", "VideoCandidate", "VideoSource", "get_source"]


def get_source(config: AppConfig) -> VideoSource:
    impl = config.settings.adapters.sources
    if impl == "fake":
        from .fake import FakeSource

        return FakeSource()
    raise NotImplementedError(f"adapters.sources: {impl} 要到 M3 才实现，现在请用 fake")
