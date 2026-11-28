"""不联网的假数据源：虚构的视频和创作者。链接用 example.com，避免和真实视频混淆。

两部分：
- 一组固定的 12 条，覆盖分类的各种情况；发布时间按“现在往前推几天”算，所以总在近 7 天内外各有几条。
- 每天另外多出 6 条新的（按日期固定生成，同一天怎么取都一样），这样每天跑一轮都有新东西可收藏。
"""

from __future__ import annotations

import random
from datetime import datetime, time, timedelta, timezone

from .base import CreatorInfo, Ranking, VideoCandidate, VideoSource

# (编号, 作者, 文案, 语言, 时长, 几天前发布, 播放, 点赞, 评论, 分享, 关联商品, 销量)
_VIDEOS = [
    (1, "goldenmax", "my golden finally stopped pulling on walks", "en", 23.0, 1, 1_200_000, 96_000, 2_100, 8_800, "No-Pull Dog Harness", 3400),
    (2, "catmomlily", "POV: your cat rejects bowl #4", "en", 18.5, 2, 850_000, 71_000, 1_500, 6_200, None, None),
    (3, "tinypawsco", "the lick mat that saved bath time", "en", 31.0, 3, 240_000, 9_800, 420, 1_100, "Silicone Lick Mat", 610),
    (4, "bunnyhaven", "bunny zoomies at 3am", "en", 12.0, 1, 90_000, 9_500, 300, 900, None, None),
    (5, "perrofeliz", "mi perro odia el baño", "es", 20.0, 2, 2_000_000, 150_000, 4_000, 12_000, None, None),
    (6, "longwatch", "full grooming routine for doodles", "en", 95.0, 2, 700_000, 40_000, 900, 2_000, None, None),
    (7, "oldbutgold", "throwback: first day home", "en", 15.0, 12, 3_000_000, 280_000, 6_000, 20_000, None, None),
    (8, "quietpost", "new toy unboxing", "en", 25.0, 4, 30_000, 600, 20, 15, None, None),
    (9, "furhomegoods", "this fountain made my cat drink more water", "en", 27.0, 5, 610_000, 33_000, 800, 2_900, "Cat Water Fountain", 1250),
    (10, "hamsterhq", "hamster maze from cardboard", "en", 44.0, 6, 520_000, 47_000, 1_200, 5_100, None, None),
    (11, "dogdadjoe", "slow feeder vs my lab", "en", 16.0, 3, 180_000, 6_000, 150, 400, "Slow Feeder Bowl", 0),
    (12, "blinkclip", "boop", "en", 4.0, 1, 900_000, 80_000, 1_000, 9_000, None, None),
]

_CREATORS = {
    "goldenmax": CreatorInfo(handle="goldenmax", followers=420_000, avg_plays_30d=310_000, tags=["dogs", "training"], is_affiliate=True),
    "catmomlily": CreatorInfo(handle="catmomlily", followers=88_000, avg_plays_30d=120_000, tags=["cats", "humor"], is_affiliate=False, email="collab@catmomlily.example.com"),
    "bunnyhaven": CreatorInfo(handle="bunnyhaven", followers=640, avg_plays_30d=5_000, tags=["small pets"], is_affiliate=False),
}


# 每天新出的那几条用的素材：(作者, 文案, 关联商品)
_DAILY_POOL = [
    ("pawsandplay", "my dog figured out the treat puzzle in 10 seconds", "Dog Treat Puzzle"),
    ("whiskerdiaries", "she waits by the fountain every morning now", "Cat Water Fountain"),
    ("corgicorner", "corgi vs the stairs, round 12", None),
    ("ragdollrose", "he only sleeps in the box the bed came in", None),
    ("labradorluna", "the lick mat bought me 20 quiet minutes", "Silicone Lick Mat"),
    ("kittenkaos", "3am zoomies, a documentary", None),
    ("bunnybarn", "first time on grass", None),
    ("groomwithme", "this brush pulled out a whole second cat", "Self-Cleaning Pet Brush"),
    ("seniordogclub", "his new ramp means couch privileges are back", "Folding Pet Ramp"),
    ("hamsterhotel", "built her a two-story burrow", None),
    ("doodledad", "slow feeder turned dinner into a 9 minute event", "Slow Feeder Bowl"),
    ("tabbytales", "the look when the automatic feeder clicks", "Automatic Pet Feeder"),
]
_PER_DAY = 6


def _url(handle: str, number: int) -> str:
    return f"https://example.com/@{handle}/video/{7390 + number}"


def _daily_videos(now: datetime, days: int = 14) -> list[VideoCandidate]:
    """近 days 天里每天新出的几条。同一天的内容只由日期决定。"""
    videos = []
    for back in range(days + 1):
        day = (now - timedelta(days=back)).date()
        rng = random.Random(day.toordinal())
        for i, (handle, caption, product) in enumerate(rng.sample(_DAILY_POOL, _PER_DAY)):
            posted = datetime.combine(day, time(hour=rng.randrange(0, 20), minute=rng.randrange(60)), timezone.utc)
            if posted > now:
                continue  # 今天还没“发布”
            plays = int(10 ** rng.uniform(4.6, 6.4))
            likes = int(plays * rng.uniform(0.02, 0.12))
            videos.append(
                VideoCandidate(
                    url=f"https://example.com/@{handle}/video/{day:%Y%m%d}{i:02d}",
                    author_handle=handle,
                    caption=f"{caption} (ep. {day:%m%d})",  # 同一句文案每天都是新的一条，带上日期好区分
                    language="en",
                    duration=round(rng.uniform(9, 55), 1),
                    posted_at=posted,
                    plays=plays,
                    likes=likes,
                    comments=likes // 40,
                    shares=likes // 12,
                    linked_product=product,
                    units_sold=int(10 ** rng.uniform(0, 3.4)) - 1 if product else None,
                )
            )
    return videos


class FakeSource(VideoSource):
    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or datetime.now(timezone.utc)

    def _all(self) -> list[VideoCandidate]:
        return self._fixed() + _daily_videos(self._now)

    def _fixed(self) -> list[VideoCandidate]:
        return [
            VideoCandidate(
                url=_url(handle, number),
                author_handle=handle,
                caption=caption,
                language=language,
                duration=duration,
                posted_at=self._now - timedelta(days=days_ago),
                cover_url=None,
                plays=plays,
                likes=likes,
                comments=comments,
                shares=shares,
                linked_product=product,
                units_sold=units,
            )
            for number, handle, caption, language, duration, days_ago, plays, likes, comments, shares, product, units in _VIDEOS
        ]

    def list_candidates(
        self, *, region: str, category: str, days: int, ranking: Ranking, limit: int = 100
    ) -> list[VideoCandidate]:
        cutoff = self._now - timedelta(days=days)
        videos = [v for v in self._all() if v.posted_at >= cutoff]
        if ranking == "sales":
            videos = [v for v in videos if v.linked_product]
            videos.sort(key=lambda v: v.units_sold or 0, reverse=True)
        else:
            videos.sort(key=lambda v: v.plays or 0, reverse=True)
        return videos[:limit]

    def get_video(self, url: str) -> VideoCandidate | None:
        return next((v for v in self._all() if v.url == url), None)

    def get_creator(self, handle: str) -> CreatorInfo | None:
        info = _CREATORS.get(handle.lstrip("@"))
        if info is None:
            return None
        return info.model_copy(update={"profile_url": f"https://example.com/@{info.handle}"})
