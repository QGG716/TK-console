"""TikTok 官方接口适配层的接口。

只包两类官方接口，不做任何浏览器或 App 的模拟操作：
- Content Posting API（开发者平台）：推到收件箱（L1）、Direct Post（L2）、查询发布状态。
- TikTok Shop Partner API：带货视频发布（L3）、联盟达人搜索、定向合作链接、站内消息、邀约配额。

M0 只定下形状和假实现；真实现分别在 M4、M5 对照当期官方文档完成，届时方法签名可能微调。
调用方（发布队列、建连）负责“先在操作台得到确认再调用”，适配层本身不做确认。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel


class TikTokError(Exception):
    """接口返回的错误。"""


class RateLimited(TikTokError):
    """被限流，稍后重试。"""


class TokenExpired(TikTokError):
    """访问令牌过期，需要刷新或重新授权。"""


class QuotaExceeded(TikTokError):
    """联盟邀约配额用完。"""


class PostCapReached(TikTokError):
    """平台对这个账号的发布数量上限到了（收件箱里待处理的太多，或当天直发太多）。过一阵再试。"""


class PublishResult(BaseModel):
    remote_id: str  # 平台返回的 publish_id
    # processing 平台处理中；inbox 已到账号收件箱，等我在 App 里发；published 已发布；failed 失败
    status: Literal["processing", "inbox", "published", "failed"]
    detail: str = ""


class PostOptions(BaseModel):
    """Direct Post 时由使用者在确认页上选的内容。字段含义见官方的 Content Sharing Guidelines。"""

    privacy_level: str  # 必须是 CreatorPostInfo.privacy_level_options 里的一个，由使用者自己选
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_organic: bool = False  # 推广自己的生意（Your brand）
    brand_content: bool = False  # 给第三方做的付费推广（Branded content）
    is_aigc: bool = False  # 含 AI 生成内容


class CreatorPostInfo(BaseModel):
    """发布确认页要显示的账号信息和这个账号当前允许的选项。"""

    username: str
    nickname: str
    privacy_level_options: list[str]
    comment_disabled: bool = False
    duet_disabled: bool = False
    stitch_disabled: bool = False
    max_video_post_duration_sec: int | None = None


class AffiliateCreator(BaseModel):
    creator_id: str
    handle: str
    followers: int | None = None


class InviteQuota(BaseModel):
    used: int
    remaining: int
    resets_at: datetime | None = None


class TikTokClient(ABC):
    # ── 发布 ──
    @abstractmethod
    def upload_to_inbox(self, account: str, video_path: Path) -> PublishResult:
        """L1：把成片推到账号收件箱。"""

    @abstractmethod
    def get_creator_info(self, account: str) -> CreatorPostInfo:
        """L2 的发布确认页用：账号昵称，以及这个账号现在能选哪些可见范围、哪些互动被关了。"""

    @abstractmethod
    def direct_post(self, account: str, video_path: Path, *, title: str, options: PostOptions) -> PublishResult:
        """L2：Direct Post 直接发布，不能挂商品。"""

    @abstractmethod
    def post_shoppable(
        self, account: str, video_path: Path, *, title: str, product_id: str, is_aigc: bool
    ) -> PublishResult:
        """L3：带商品发布。"""

    @abstractmethod
    def get_publish_status(self, account: str, remote_id: str) -> PublishResult:
        """轮询一条发布任务的结果。"""

    # ── 联盟建连 ──
    @abstractmethod
    def search_affiliate_creator(self, handle: str) -> AffiliateCreator | None:
        """按账号名查联盟达人；不是联盟达人返回 None。"""

    @abstractmethod
    def get_invite_quota(self) -> InviteQuota:
        """邀约配额的已用和剩余（与 Seller Center 共用）。"""

    @abstractmethod
    def generate_collab_link(
        self, creator_id: str, *, product_id: str, commission_rate: float, with_sample: bool
    ) -> str:
        """生成定向合作链接。"""

    @abstractmethod
    def send_message(self, creator_id: str, body: str) -> str:
        """给联盟达人发站内消息，返回消息 id。会消耗邀约配额。"""
