"""邮件发送与回复识别。用哪个实现由 config/settings.yaml 的 adapters.mail 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import Mailer, MailError, MailReply

__all__ = ["MailError", "MailReply", "Mailer", "get_mailer"]


def get_mailer(config: AppConfig) -> Mailer:
    impl = config.settings.adapters.mail
    if impl == "fake":
        from .fake import FakeMailer

        return FakeMailer()
    raise NotImplementedError(f"adapters.mail: {impl} 要到 M5 才实现，现在请用 fake")
