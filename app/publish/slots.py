"""排期：每个账号每天有 daily_limit 个发布时刻，均匀排在发布时段里（洛杉矶时间）。

例如每天 2 条、时段 17:00–21:00，两个时刻是 18:00 和 20:00。
一个时刻只排一条，所以排期本身就保证了“每个账号每天不超过上限”。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import PublishSettings

from .settings import parse_time

TZ = ZoneInfo("America/Los_Angeles")
SEARCH_DAYS = 365


def local_day(moment: datetime) -> date:
    return moment.astimezone(TZ).date()


def day_slots(day: date, publish: PublishSettings) -> list[datetime]:
    """某一天的发布时刻（带时区的 UTC）。"""
    if publish.daily_limit <= 0:
        return []
    start = datetime.combine(day, parse_time(publish.window.start), TZ)
    end = datetime.combine(day, parse_time(publish.window.end), TZ)
    step = (end - start) / publish.daily_limit
    return [(start + step * (i + 0.5)).astimezone(timezone.utc).replace(microsecond=0) for i in range(publish.daily_limit)]


def next_free_slot(
    taken: set[datetime], now: datetime, publish: PublishSettings, *, after_day: date | None = None
) -> datetime | None:
    """now 之后最早的一个空着的发布时刻；after_day 给了就从它的后一天找起。每日上限是 0 时返回 None。"""
    if publish.daily_limit <= 0:
        return None
    day = local_day(now) if after_day is None else after_day + timedelta(days=1)
    for _ in range(SEARCH_DAYS):
        for slot in day_slots(day, publish):
            if slot > now and slot not in taken:
                return slot
        day += timedelta(days=1)
    return None
