"""邮件适配层的接口：发一封信、取回复。

调用方负责“先在操作台得到确认再发”和 CAN-SPAM 要求的落款（真实发件人、实际地址、退订方式）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from pydantic import BaseModel


class MailError(Exception):
    """发信或收信失败。"""


class MailReply(BaseModel):
    from_addr: str
    subject: str
    body: str
    received_at: datetime  # 带时区的 UTC
    in_reply_to: str | None = None  # 对应 send() 返回的 message_id


class Mailer(ABC):
    @abstractmethod
    def send(self, to: str, subject: str, body: str) -> str:
        """发一封信，返回 message_id。"""

    @abstractmethod
    def fetch_replies(self, since: datetime) -> list[MailReply]:
        """取 since 之后收到的回复。"""
