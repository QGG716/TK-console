"""候选视频数据适配。用哪个实现由 config/settings.yaml 的 adapters.sources 决定。

三个方法：取候选列表、取单条视频、取创作者（见 base.py）。
- fake：不联网的虚构数据，每天会多出几条新的。
- manual：不接供应商接口，候选来自使用者放进 data/inbox/ 的表格（见 manual.py）。
- 供应商的真实现要等选定供应商、拿到账号核对字段后再写。

参考视频文件的自动下载是另一回事，见 download.py：默认关闭，只有 download.mode: auto 时才加载。
"""

from __future__ import annotations

from datetime import datetime

from app.config import AppConfig

from .base import CreatorInfo, VideoCandidate, VideoSource

__all__ = ["CreatorInfo", "VideoCandidate", "VideoSource", "get_source"]


def get_source(config: AppConfig, now: datetime | None = None) -> VideoSource:
    """now 只用于测试和补跑：让数据源把某个时刻当作“现在”。"""
    impl = config.settings.adapters.sources
    if impl == "fake":
        from .fake import FakeSource

        return FakeSource(now=now)
    if impl == "manual":
        from .manual import ManualSource

        return ManualSource(config.data_dir / "inbox", now=now)
    raise NotImplementedError(f"adapters.sources: {impl} 还没有实现")
