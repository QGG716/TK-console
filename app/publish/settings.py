"""发布设置的读写：每个账号的级别、每日上限、发布时段，都在 config/settings.yaml 的 publish 一节。

这几项可以在设置页上改，所以这里每次用到都重新读文件（操作台和 worker 是两个进程，
各自启动时读到的配置会过时）。保存时只重写 publish 这一节，文件其余部分和注释原样不动。
"""

from __future__ import annotations

import re
from datetime import time

import yaml
from pydantic import ValidationError

from app.config import AppConfig, ConfigError, PublishSettings, Settings

_ACCOUNT_NAME = re.compile(r"^[\w.\-]{1,40}$")
_TOP_LEVEL = re.compile(r"^\S")


def current(config: AppConfig) -> PublishSettings:
    """现在生效的发布设置。文件读不了或写坏了时退回启动时读到的那份。"""
    path = config.root / "config" / "settings.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return Settings.model_validate(raw).publish
    except (OSError, yaml.YAMLError, ValidationError):
        return config.settings.publish


def parse_time(text: str) -> time:
    hour, minute = text.split(":")
    return time(int(hour), int(minute))


def check(publish: PublishSettings) -> None:
    """保存前的检查，不合规抛 ConfigError（消息面向使用者）。"""
    if parse_time(publish.window.end) <= parse_time(publish.window.start):
        raise ConfigError("发布时段的结束时间要晚于开始时间")
    names = [account.name for account in publish.accounts]
    if len(set(names)) != len(names):
        raise ConfigError("账号名不能重复")
    for name in names:
        if not _ACCOUNT_NAME.match(name):
            raise ConfigError(f"账号名 {name!r} 只能用字母、数字、点、横线、下划线，最长 40 个字符")


def render_block(publish: PublishSettings) -> str:
    lines = [
        "publish:",
        f"  daily_limit: {publish.daily_limit}            # 每个账号每天最多排几条",
        "  window:                   # 发布时段，洛杉矶时间",
        f'    start: "{publish.window.start}"',
        f'    end: "{publish.window.end}"',
    ]
    if publish.accounts:
        lines.append("  accounts:                 # 在操作台的设置页里增删和调级别")
        lines += [f"    - {{name: {account.name}, level: {account.level}}}" for account in publish.accounts]
    else:
        lines.append("  accounts: []              # 在操作台的设置页里添加；没有账号时按手动发布（L0）处理")
    lines.append("                            # level 取 L0 手动 / L1 草稿箱 / L2 公开直发 / L3 带货直发")
    return "\n".join(lines) + "\n"


def save(config: AppConfig, publish: PublishSettings) -> None:
    """把发布设置写回 config/settings.yaml：只替换 publish 这一节。"""
    check(publish)
    path = config.root / "config" / "settings.yaml"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.startswith("publish:")), None)
    if start is None:
        raise ConfigError("config/settings.yaml 里找不到 publish 一节")
    end = next((i for i in range(start + 1, len(lines)) if _TOP_LEVEL.match(lines[i])), len(lines))
    text = "".join(lines[:start]) + render_block(publish) + "\n" + "".join(lines[end:])
    # 写之前确认整份文件仍然是合法的配置，免得把文件写坏
    try:
        reloaded = Settings.model_validate(yaml.safe_load(text)).publish
    except (yaml.YAMLError, ValidationError) as exc:
        raise ConfigError(f"发布设置没有保存：生成的配置不合法（{exc}）") from exc
    if reloaded != publish:
        raise ConfigError("发布设置没有保存：写回去的内容和要保存的不一致")
    path.write_text(text, encoding="utf-8")
