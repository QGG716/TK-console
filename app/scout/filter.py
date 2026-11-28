"""粗筛与去重：两个榜单合并去重，只留英语、时长在范围内、近几天发布、还没收藏过的。

数据源没给的项（语言、时长、发布时间是 None）不当作不合格：没法判断的留给后面的打分去看。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.config import Persona
from app.sources import VideoCandidate
from app.sources.urls import normalize_url

DUPLICATE = "榜单里重复"
KNOWN = "已经收藏过"
LANGUAGE = "不是英语"
DURATION = "时长不在范围内"
TOO_OLD = "发布太久"


@dataclass
class FilterResult:
    kept: list[VideoCandidate] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)  # 原因 → 条数

    def drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1


def merge(candidates: list[VideoCandidate]) -> tuple[list[VideoCandidate], int]:
    """按链接去重（同一条视频会同时出现在销量榜和播放榜上）。返回去重后的列表和去掉的条数。

    两份数据有出入时，每一项取有值的那个；都有值取先出现的。
    """
    merged: dict[str, VideoCandidate] = {}
    duplicates = 0
    for candidate in candidates:
        url = normalize_url(candidate.url)
        candidate = candidate.model_copy(update={"url": url})
        if url not in merged:
            merged[url] = candidate
            continue
        duplicates += 1
        first = merged[url]
        filled = {
            name: getattr(candidate, name)
            for name in VideoCandidate.model_fields
            if getattr(first, name) in (None, "") and getattr(candidate, name) not in (None, "")
        }
        if filled:
            merged[url] = first.model_copy(update=filled)
    return list(merged.values()), duplicates


def coarse_filter(
    candidates: list[VideoCandidate], persona: Persona, known_urls: set[str], now: datetime
) -> FilterResult:
    result = FilterResult()
    unique, duplicates = merge(candidates)
    if duplicates:
        result.dropped[DUPLICATE] = duplicates

    language = persona.language.lower().split("-")[0]  # en-US → en
    cutoff = now - timedelta(days=persona.candidate.days)
    for candidate in unique:
        if candidate.url in known_urls:
            result.drop(KNOWN)
        elif candidate.language is not None and candidate.language.lower().split("-")[0] != language:
            result.drop(LANGUAGE)
        elif candidate.duration is not None and not (
            persona.candidate.min_sec <= candidate.duration <= persona.candidate.max_sec
        ):
            result.drop(DURATION)
        elif candidate.posted_at is not None and candidate.posted_at < cutoff:
            result.drop(TOO_OLD)
        else:
            result.kept.append(candidate)
    return result
