"""配置加载：.env（密钥）、config/settings.yaml、personas/mmu.yaml、config/qc_rules.yaml。

启动时一次性校验；缺项或写错时抛 ConfigError，消息里直接给出文件名和字段名。
密钥只从 .env / 环境变量读取，用 SecretStr 包住，不会出现在日志或报错里。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ConfigError(Exception):
    """配置缺项或不合法。消息面向使用者，直接说明哪个文件的哪一项。"""


def _check_hhmm(value: str) -> str:
    if not _HHMM.match(value):
        raise ValueError('时间要写成带引号的 "HH:MM"，例如 "22:30"')
    return value


class _Strict(BaseModel):
    """不认识的字段直接报错，避免拼错了却悄悄不生效。"""

    model_config = ConfigDict(extra="forbid")


# ── config/settings.yaml ─────────────────────────────────────────────


class DownloadSettings(_Strict):
    mode: Literal["manual", "auto"]


class LLMSettings(_Strict):
    model: str = Field(min_length=1)
    batch_model: str = Field(min_length=1)


class StoryboardSettings(_Strict):
    scene_threshold: float = Field(gt=0)
    min_shot_sec: float = Field(ge=0)
    whisper_model: str = Field(min_length=1)
    whisper_device: Literal["cpu", "cuda"]


class SafeMargin(_Strict):
    """成片（1080×1920）四边被 TikTok 界面挡住的像素，字幕要排在里面。"""

    top: int = Field(ge=0, lt=960)
    bottom: int = Field(ge=0, lt=960)
    left: int = Field(ge=0, lt=540)
    right: int = Field(ge=0, lt=540)


class RemakeSettings(_Strict):
    ai_max_ratio: float = Field(ge=0, le=1)
    gap_max_ratio: float = Field(ge=0, le=1)
    frame_similarity_max: float = Field(gt=0, le=1)
    copy_overlap_max: float = Field(gt=0, le=1)
    loudness_lufs: float = Field(ge=-30, le=-5)
    duration_min_sec: float = Field(gt=0)
    duration_max_sec: float = Field(gt=0)
    safe_margin: SafeMargin


class PublishWindow(_Strict):
    start: str
    end: str

    _hhmm = field_validator("start", "end")(_check_hhmm)


PublishLevel = Literal["L0", "L1", "L2", "L3"]


class PublishAccount(_Strict):
    name: str = Field(min_length=1)
    level: PublishLevel


class PublishSettings(_Strict):
    daily_limit: int = Field(ge=0)
    window: PublishWindow
    accounts: list[PublishAccount]


class OutreachSettings(_Strict):
    cooldown_days: int = Field(ge=0)


class WorkerSettings(_Strict):
    poll_seconds: float = Field(gt=0)
    max_attempts: int = Field(ge=1)


class AdapterSettings(_Strict):
    llm: Literal["fake", "anthropic"]
    sources: Literal["fake", "manual"]
    tiktok: Literal["fake", "official"]
    gen: Literal["fake"]
    mail: Literal["fake", "smtp"]


class Settings(_Strict):
    download: DownloadSettings
    llm: LLMSettings
    storyboard: StoryboardSettings
    remake: RemakeSettings
    publish: PublishSettings
    outreach: OutreachSettings
    worker: WorkerSettings
    adapters: AdapterSettings


# ── personas/mmu.yaml ────────────────────────────────────────────────


class CandidateRange(_Strict):
    days: int = Field(ge=1)
    min_sec: float = Field(ge=0)
    max_sec: float = Field(gt=0)


class Thresholds(_Strict):
    commerce_min_units: int = Field(ge=0)
    viral_min_plays: int = Field(ge=0)
    viral_min_engagement: float = Field(ge=0, le=1)


class Persona(_Strict):
    name: str = Field(min_length=1)
    location: str
    timezone: str
    language: str
    niche: str
    run_at: str
    daily_favorites_max: int = Field(ge=1)
    min_score: int = Field(ge=0, le=100)
    candidate: CandidateRange
    thresholds: Thresholds
    taste: dict[str, str]

    _hhmm = field_validator("run_at")(_check_hhmm)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"不认识的时区 {value!r}") from exc
        return value

    @field_validator("taste")
    @classmethod
    def _five_tastes(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) != 5:
            raise ValueError(f"要正好 5 项（每项 0–20 分，合计 100），现在是 {len(value)} 项")
        return value


# ── config/qc_rules.yaml ─────────────────────────────────────────────


class QCRule(_Strict):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)


class QCRules(_Strict):
    rules: list[QCRule] = Field(min_length=1)


# ── .env ─────────────────────────────────────────────────────────────


class Secrets(BaseSettings):
    """全部可空；哪个适配层换成真实现，对应的项才变成必填（见 REQUIRED_SECRETS）。"""

    model_config = SettingsConfigDict(extra="ignore", env_file_encoding="utf-8")

    anthropic_api_key: SecretStr | None = None
    source_api_key: SecretStr | None = None
    tiktok_client_key: SecretStr | None = None
    tiktok_client_secret: SecretStr | None = None
    tiktok_shop_app_key: SecretStr | None = None
    tiktok_shop_app_secret: SecretStr | None = None
    gen_api_key: SecretStr | None = None
    smtp_host: str | None = None
    smtp_port: int | None = None
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    mail_from: str | None = None
    mail_postal_address: str | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _blank_is_missing(cls, value: Any) -> Any:
        # .env.example 里留空的占位（KEY=）等同于没填
        if isinstance(value, str) and not value.strip():
            return None
        return value

    def is_set(self, env_name: str) -> bool:
        return getattr(self, env_name.lower()) is not None


# (适配层, 实现名) → 需要的 .env 变量
REQUIRED_SECRETS: dict[tuple[str, str], list[str]] = {
    ("llm", "anthropic"): ["ANTHROPIC_API_KEY"],
    ("tiktok", "official"): ["TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET"],
    ("mail", "smtp"): [
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "MAIL_FROM",
        "MAIL_POSTAL_ADDRESS",
    ],
}

DATA_SUBDIRS = ("inbox", "library/viral", "library/commerce", "projects", "outbox")


@dataclass(frozen=True)
class AppConfig:
    root: Path
    data_dir: Path
    settings: Settings
    persona: Persona
    qc_rules: QCRules
    secrets: Secrets

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    def ensure_dirs(self) -> None:
        for sub in DATA_SUBDIRS:
            (self.data_dir / sub).mkdir(parents=True, exist_ok=True)


def _describe(exc: ValidationError) -> list[str]:
    lines = []
    for err in exc.errors():
        name = ".".join(str(part) for part in err["loc"]) or "(整个文件)"
        if err["type"] == "missing":
            lines.append(f"缺少 {name}")
        elif err["type"] == "extra_forbidden":
            lines.append(f"不认识的项 {name}（是不是拼错了？）")
        else:
            lines.append(f"{name}：{err['msg']}")
    return lines


def _load_yaml(path: Path, model: type[BaseModel], label: str) -> Any:
    if not path.is_file():
        raise ConfigError(f"找不到配置文件 {label}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"{label} 不是合法的 YAML：{exc}") from exc
    try:
        return model.model_validate(raw if raw is not None else {})
    except ValidationError as exc:
        raise ConfigError(f"{label} 有问题：\n  - " + "\n  - ".join(_describe(exc))) from exc


def load_config(
    root: Path | None = None,
    data_dir: Path | None = None,
    env_file: Path | None = None,
) -> AppConfig:
    """读取并校验全部配置。

    root 默认是工程根目录（可用环境变量 TK_ROOT 覆盖），
    data_dir 默认是 root/data（可用 TK_DATA_DIR 覆盖），env_file 默认是 root/.env。
    """
    root = Path(root or os.environ.get("TK_ROOT") or PROJECT_ROOT).resolve()
    data_dir = Path(data_dir or os.environ.get("TK_DATA_DIR") or root / "data").resolve()
    env_file = env_file or root / ".env"

    settings = _load_yaml(root / "config" / "settings.yaml", Settings, "config/settings.yaml")
    persona = _load_yaml(root / "personas" / "mmu.yaml", Persona, "personas/mmu.yaml")
    qc_rules = _load_yaml(root / "config" / "qc_rules.yaml", QCRules, "config/qc_rules.yaml")

    try:
        secrets = Secrets(_env_file=env_file if env_file.is_file() else None)
    except ValidationError as exc:
        # 只报变量名，不带出值
        names = ", ".join(str(err["loc"][0]).upper() for err in exc.errors())
        raise ConfigError(f".env 里这些项的格式不对：{names}") from exc

    missing: list[str] = []
    for layer, impl in settings.adapters.model_dump().items():
        for env_name in REQUIRED_SECRETS.get((layer, impl), []):
            if not secrets.is_set(env_name):
                missing.append(f"{env_name}（adapters.{layer}: {impl} 需要）")
    if missing:
        raise ConfigError(".env 缺少：\n  - " + "\n  - ".join(missing))

    return AppConfig(
        root=root,
        data_dir=data_dir,
        settings=settings,
        persona=persona,
        qc_rules=qc_rules,
        secrets=secrets,
    )
