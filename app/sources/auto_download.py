"""自动下载适配器。只有 download.mode: auto 时才会被导入（见 download.py）。

现在只有外壳：用什么方式下载还没定。两条路各有代价，需要使用者决定：
- 用数据供应商接口返回的视频文件地址（要看选定的供应商给不给）；
- 用第三方下载工具直接从 TikTok 抓（非官方途径，平台可能限制）。
定下来之前，打开 auto 模式会在下载那一步明确报错，其余流程不受影响。
"""

from __future__ import annotations

from pathlib import Path

from app.config import AppConfig

from .download import DownloadError, VideoDownloader


class AutoDownloader(VideoDownloader):
    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def download(self, url: str, out_dir: Path) -> Path:
        raise DownloadError(
            "自动下载还没有接好：下载方式未定。请先把 config/settings.yaml 的 download.mode 改回 manual，"
            "把视频文件手动放进 data/inbox/"
        )
