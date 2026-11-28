"""不联网的假邮箱：发出的信记在 sent 里，回复用 add_reply 手动塞进来。"""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import count

from .base import Mailer, MailReply


class FakeMailer(Mailer):
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self._replies: list[MailReply] = []
        self._ids = count(1)

    def send(self, to: str, subject: str, body: str) -> str:
        message_id = f"<fake-{next(self._ids)}@example.com>"
        self.sent.append({"id": message_id, "to": to, "subject": subject, "body": body})
        return message_id

    def add_reply(self, message_id: str, body: str, received_at: datetime | None = None) -> None:
        original = next(m for m in self.sent if m["id"] == message_id)
        self._replies.append(
            MailReply(
                from_addr=original["to"],
                subject="Re: " + original["subject"],
                body=body,
                received_at=received_at or datetime.now(timezone.utc),
                in_reply_to=message_id,
            )
        )

    def fetch_replies(self, since: datetime) -> list[MailReply]:
        return [r for r in self._replies if r.received_at >= since]
