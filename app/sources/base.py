"""候选视频数据适配层的接口：取候选列表、取单条视频、取创作者。

供应商（FastMoss / Kalodata / EchoTik）未定；字段以 M3 拿到试用账号后核对的为准，
供应商给不出的字段保持 None，不要猜。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

Ranking = Literal["sales", "plays"]  # 销量榜 / 播放榜


class VideoCandidate(BaseModel):
    url: str
    author_handle: str
    caption: str = ""
    language: str | None = None  # 例如 "en"
    duration: float | None = None  # 秒
    posted_at: datetime | None = None  # 带时区的 UTC
    cover_url: str | None = None
    plays: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    linked_product: str | None = None  # 挂的或关联的商品
    units_sold: int | None = None  # 该视频的关联销量


class CreatorInfo(BaseModel):
    handle: str
    profile_url: str | None = None
    followers: int | None = None
    avg_plays_30d: int | None = None
    tags: list[str] = []
    is_affiliate: bool | None = None
    email: str | None = None  # 主页公开的商务邮箱


class VideoSource(ABC):
    @abstractmethod
    def list_candidates(
        self, *, region: str, category: str, days: int, ranking: Ranking, limit: int = 100
    ) -> list[VideoCandidate]:
        """取某地区、某类目、近 days 天的榜单视频。"""

    @abstractmethod
    def get_video(self, url: str) -> VideoCandidate | None:
        """按链接取单条视频；查不到返回 None。"""

    @abstractmethod
    def get_creator(self, handle: str) -> CreatorInfo | None:
        """按账号名取创作者资料；查不到返回 None。"""
