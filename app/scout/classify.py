"""按阈值分类：带货 / 爆款 / 丢弃，带货且同时达到爆款线的加“爆”标记。

两个条件：
- 卖得动：挂了商品（或数据里有关联商品），而且关联销量达到 commerce_min_units。
- 传得开：播放达到 viral_min_plays，或互动率 (点赞+评论+分享)/播放 达到 viral_min_engagement。

卖得动 → 带货；同时传得开 → 带货并加“爆”。卖不动但传得开 → 爆款。都不满足 → 丢弃。
“达到”都包含等于。数据源没给的数字按“不知道”处理，不当作达标。

SPEC 的写法是“没挂商品且播放或互动率达标记为爆款”。挂了商品但销量没达标、播放却达标的视频，
这里也记为爆款：它作为“怎么留住人”的参考并不因为挂了一个没卖动的商品而变差。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Thresholds
from app.db.models import LABEL_COMMERCE, LABEL_VIRAL
from app.sources import VideoCandidate


@dataclass(frozen=True)
class Classification:
    label: str | None  # viral / commerce；None 表示丢弃
    hot: bool = False  # 带货且同时达到爆款线
    engagement: float | None = None


def engagement_rate(candidate: VideoCandidate) -> float | None:
    """互动率：(点赞+评论+分享)/播放。没有播放数，或三项互动一项都没有时返回 None。"""
    parts = (candidate.likes, candidate.comments, candidate.shares)
    if not candidate.plays or all(part is None for part in parts):
        return None
    return sum(part or 0 for part in parts) / candidate.plays


def classify(candidate: VideoCandidate, thresholds: Thresholds) -> Classification:
    engagement = engagement_rate(candidate)
    sells = (
        bool(candidate.linked_product)
        and candidate.units_sold is not None
        and candidate.units_sold >= thresholds.commerce_min_units
    )
    spreads = (candidate.plays is not None and candidate.plays >= thresholds.viral_min_plays) or (
        engagement is not None and engagement >= thresholds.viral_min_engagement
    )
    if sells:
        return Classification(LABEL_COMMERCE, hot=spreads, engagement=engagement)
    if spreads:
        return Classification(LABEL_VIRAL, engagement=engagement)
    return Classification(None, engagement=engagement)
