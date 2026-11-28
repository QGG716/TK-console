"""不联网的假数据源：一组固定的虚构视频和创作者，覆盖分类的各种情况。

链接用 example.com，避免和真实视频混淆。发布时间按“现在往前推几天”算，所以总在近 7 天内外各有几条。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


def _url(handle: str, number: int) -> str:
    return f"https://example.com/@{handle}/video/{7390 + number}"


class FakeSource(VideoSource):
    def __init__(self, now: datetime | None = None) -> None:
        self._now = now or datetime.now(timezone.utc)

    def _all(self) -> list[VideoCandidate]:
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
