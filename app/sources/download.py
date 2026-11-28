"""参考视频文件从哪来。

默认是 manual：使用者自己把视频文件放进 data/inbox/，系统只负责配对，这个模块什么都不加载。
只有 config/settings.yaml 里 download.mode 是 auto 时，才会导入自动下载适配器（auto_download.py）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from app.config import AppConfig


class DownloadError(Exception):
    """下载失败。消息面向使用者。"""


class VideoDownloader(ABC):
    @abstractmethod
    def download(self, url: str, out_dir: Path) -> Path:
        """把 url 指向的视频下载到 out_dir，返回文件路径。"""


def get_downloader(config: AppConfig) -> VideoDownloader | None:
    """manual 模式返回 None；auto 模式才加载自动下载适配器。"""
    if config.settings.download.mode != "auto":
        return None
    from .auto_download import AutoDownloader  # 只在这里导入：配置关闭时这个文件不会被加载

    return AutoDownloader(config)
