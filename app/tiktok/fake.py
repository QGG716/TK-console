"""不联网的假 TikTok 客户端：状态全在内存里，什么都不会真的发出去。

- 发布：第一次返回 processing，轮询一次后变成 inbox（L1）或 published（L2、L3）。
- fail_next：设成一个异常后，下一次调用会抛它（只抛一次），用来测限流、令牌过期。
- 邀约配额：每发一条站内消息用掉一个，用完抛 QuotaExceeded。
"""

from __future__ import annotations

from itertools import count
from pathlib import Path

from .base import (
    AffiliateCreator,
    CreatorPostInfo,
    InviteQuota,
    PostOptions,
    PublishResult,
    QuotaExceeded,
    TikTokClient,
)


class FakeTikTok(TikTokClient):
    def __init__(self, invite_quota: int = 200, affiliates: dict[str, int] | None = None) -> None:
        self.fail_next: Exception | None = None
        self.posts: dict[str, dict] = {}  # remote_id → 发布内容与状态
        self.messages: list[dict] = []
        self._ids = count(1)
        self._quota_total = invite_quota
        # 账号名 → 粉丝数；默认认识假数据源里的一位联盟达人
        self._affiliates = affiliates if affiliates is not None else {"goldenmax": 420_000}

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc

    def _submit(self, kind: str, final: str, account: str, video_path: Path, **fields) -> PublishResult:
        self._maybe_fail()
        remote_id = f"fake-{kind}-{next(self._ids)}"
        self.posts[remote_id] = {
            "account": account,
            "video_path": str(video_path),
            "status": "processing",
            "final": final,
            **fields,
        }
        return PublishResult(remote_id=remote_id, status="processing")

    def upload_to_inbox(self, account: str, video_path: Path) -> PublishResult:
        return self._submit("inbox", "inbox", account, video_path)

    def get_creator_info(self, account: str) -> CreatorPostInfo:
        self._maybe_fail()
        return CreatorPostInfo(
            username=account,
            nickname=f"{account}（假账号）",
            privacy_level_options=["PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY"],
            stitch_disabled=True,
            max_video_post_duration_sec=600,
        )

    def direct_post(self, account: str, video_path: Path, *, title: str, options: PostOptions) -> PublishResult:
        return self._submit("post", "published", account, video_path, title=title, **options.model_dump())

    def post_shoppable(
        self, account: str, video_path: Path, *, title: str, product_id: str, is_aigc: bool
    ) -> PublishResult:
        return self._submit(
            "shop", "published", account, video_path, title=title, product_id=product_id, is_aigc=is_aigc
        )

    def get_publish_status(self, account: str, remote_id: str) -> PublishResult:
        self._maybe_fail()
        post = self.posts.get(remote_id)
        if post is None:
            # 进程重启后内存里的记录没了：按编号的写法认出它是哪种发布，直接给最终状态
            if remote_id.startswith("fake-inbox-"):
                return PublishResult(remote_id=remote_id, status="inbox")
            if remote_id.startswith(("fake-post-", "fake-shop-")):
                return PublishResult(remote_id=remote_id, status="published")
            return PublishResult(remote_id=remote_id, status="failed", detail="查不到这条发布任务")
        post["status"] = post["final"]
        return PublishResult(remote_id=remote_id, status=post["status"])

    def search_affiliate_creator(self, handle: str) -> AffiliateCreator | None:
        self._maybe_fail()
        handle = handle.lstrip("@")
        if handle not in self._affiliates:
            return None
        return AffiliateCreator(creator_id=f"fake-creator-{handle}", handle=handle, followers=self._affiliates[handle])

    def get_invite_quota(self) -> InviteQuota:
        self._maybe_fail()
        used = len(self.messages)
        return InviteQuota(used=used, remaining=max(0, self._quota_total - used))

    def generate_collab_link(
        self, creator_id: str, *, product_id: str, commission_rate: float, with_sample: bool
    ) -> str:
        self._maybe_fail()
        return f"https://example.com/collab/{creator_id}/{product_id}"

    def send_message(self, creator_id: str, body: str) -> str:
        self._maybe_fail()
        if len(self.messages) >= self._quota_total:
            raise QuotaExceeded("邀约配额已用完")
        message_id = f"fake-msg-{next(self._ids)}"
        self.messages.append({"id": message_id, "creator_id": creator_id, "body": body})
        return message_id
