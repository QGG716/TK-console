"""手动数据源：不接任何供应商的接口，候选视频来自使用者自己放进 data/inbox/ 的表格。

表格是 CSV，文件名以 candidates 开头（例如 candidates.csv、candidates-1128.csv），第一行是列名，
列名就是 VideoCandidate 的字段名。只有 url 必填，其余没有的列或空着的格子按“没有这项数据”处理：

    url,author_handle,caption,language,duration,posted_at,cover_url,plays,likes,comments,shares,linked_product,units_sold

posted_at 写 ISO 格式（2026-11-27 或 2026-11-27T18:30:00+00:00），不带时区的按 UTC 算。
从供应商网页后台导出的榜单，把列名改成上面这些就能用。
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import ValidationError

from .base import CreatorInfo, Ranking, VideoCandidate, VideoSource
from .urls import normalize_url, parse_video_url, profile_url

_INT_FIELDS = ("plays", "likes", "comments", "shares", "units_sold")
_TEXT_FIELDS = ("caption", "language", "cover_url", "linked_product")


def _number(text: str) -> float | None:
    text = text.replace(",", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def _row_to_candidate(row: dict[str, str]) -> VideoCandidate | None:
    cell = lambda name: (row.get(name) or "").strip()  # noqa: E731
    url = cell("url")
    if not url:
        return None
    handle = cell("author_handle").lstrip("@") or (parse_video_url(url)[0] or "")
    data: dict = {"url": normalize_url(url), "author_handle": handle}
    for name in _TEXT_FIELDS:
        if cell(name):
            data[name] = cell(name)
    for name in _INT_FIELDS:
        value = _number(cell(name))
        if value is not None:
            data[name] = int(value)
    data["duration"] = _number(cell("duration"))
    if cell("posted_at"):
        try:
            posted = datetime.fromisoformat(cell("posted_at"))
        except ValueError:
            posted = None
        if posted is not None:
            data["posted_at"] = posted if posted.tzinfo else posted.replace(tzinfo=timezone.utc)
    try:
        return VideoCandidate(**data)
    except ValidationError:
        return None


class ManualSource(VideoSource):
    def __init__(self, inbox: Path, now: datetime | None = None) -> None:
        self._inbox = inbox
        self._now = now

    def _all(self) -> list[VideoCandidate]:
        found: dict[str, VideoCandidate] = {}
        if not self._inbox.is_dir():
            return []
        for path in sorted(self._inbox.glob("candidates*.csv")):
            with path.open(newline="", encoding="utf-8-sig") as handle:
                for row in csv.DictReader(handle):
                    candidate = _row_to_candidate(row)
                    if candidate is not None:
                        found[candidate.url] = candidate  # 同一条在后面的表里再出现，以后面的为准
        return list(found.values())

    def list_candidates(
        self, *, region: str, category: str, days: int, ranking: Ranking, limit: int = 100
    ) -> list[VideoCandidate]:
        # 地区和类目在这里不起作用：表格是使用者自己按地区和类目导出的
        cutoff = (self._now or datetime.now(timezone.utc)) - timedelta(days=days)
        videos = [v for v in self._all() if v.posted_at is None or v.posted_at >= cutoff]
        if ranking == "sales":
            videos = [v for v in videos if v.linked_product]
            videos.sort(key=lambda v: v.units_sold or 0, reverse=True)
        else:
            videos.sort(key=lambda v: v.plays or 0, reverse=True)
        return videos[:limit]

    def get_video(self, url: str) -> VideoCandidate | None:
        """表格里有就用表格里的数据；没有时只能从链接里读出作者，其余数据都没有。"""
        wanted = normalize_url(url)
        known = next((v for v in self._all() if v.url == wanted), None)
        if known is not None:
            return known
        handle, _video_id = parse_video_url(wanted)
        if handle is None:
            return None
        return VideoCandidate(url=wanted, author_handle=handle)

    def get_creator(self, handle: str) -> CreatorInfo | None:
        """没有数据接口，只能给出账号名；粉丝数这些留空。"""
        handle = handle.lstrip("@").strip()
        return CreatorInfo(handle=handle) if handle else None


__all__ = ["ManualSource", "profile_url"]
