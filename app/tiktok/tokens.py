"""TikTok 账号的授权令牌：存在 data/tiktok_tokens.json（data/ 不进版本库，文件只有本人可读写）。

令牌是授权后平台发给这台电脑的，不是 .env 里那种事先配好的密钥，所以单独存；不写进日志。
按操作台里给账号起的名字存取。访问令牌约 2 小时过期，刷新令牌每次刷新都会换一个新的，
所以每次刷新后都要把新的一对存回来。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

FILE_NAME = "tiktok_tokens.json"

SCOPE_UPLOAD = "video.upload"  # 推到收件箱（L1）
SCOPE_PUBLISH = "video.publish"  # 公开直发（L2）
SCOPE_FAKE_SHOP = "fake.shop"  # 只有假客户端会给：用来演示带货直发（L3）


class TokenSet(BaseModel):
    access_token: str
    refresh_token: str
    open_id: str = ""
    scope: str = ""  # 逗号分隔
    expires_at: datetime
    refresh_expires_at: datetime
    fake: bool = False  # 假客户端“连接”出来的，不是真授权

    @property
    def scopes(self) -> set[str]:
        return {part.strip() for part in self.scope.split(",") if part.strip()}

    def expired(self, now: datetime | None = None, margin_sec: int = 300) -> bool:
        """访问令牌是否已经过期或马上过期（留几分钟余量）。"""
        return (now or datetime.now(timezone.utc)) >= self.expires_at - timedelta(seconds=margin_sec)

    def refresh_expired(self, now: datetime | None = None) -> bool:
        return (now or datetime.now(timezone.utc)) >= self.refresh_expires_at

    @classmethod
    def from_response(cls, data: dict, now: datetime | None = None) -> TokenSet:
        """从令牌接口的返回里取值；有效期按返回的秒数算，不写死。"""
        now = now or datetime.now(timezone.utc)
        return cls(
            access_token=data["access_token"],
            refresh_token=data["refresh_token"],
            open_id=data.get("open_id", ""),
            scope=data.get("scope", ""),
            expires_at=now + timedelta(seconds=int(data["expires_in"])),
            refresh_expires_at=now + timedelta(seconds=int(data["refresh_expires_in"])),
        )


class TokenStore:
    def __init__(self, data_dir: Path) -> None:
        self._path = data_dir / FILE_NAME

    def _load(self) -> dict[str, dict]:
        if not self._path.is_file():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict[str, dict]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        # 先建成只有本人可读写的文件再写内容
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(tmp, self._path)

    def get(self, account: str) -> TokenSet | None:
        raw = self._load().get(account)
        return TokenSet.model_validate(raw) if raw else None

    def put(self, account: str, tokens: TokenSet) -> None:
        data = self._load()
        data[account] = json.loads(tokens.model_dump_json())
        self._save(data)

    def delete(self, account: str) -> None:
        data = self._load()
        if data.pop(account, None) is not None:
            self._save(data)

    def accounts(self) -> list[str]:
        return sorted(self._load())
