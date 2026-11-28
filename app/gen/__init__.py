"""AI 生成适配，只用于辅助镜头。用哪个实现由 config/settings.yaml 的 adapters.gen 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import GenError, ShotGenerator

__all__ = ["GenError", "ShotGenerator", "get_generator"]


def get_generator(config: AppConfig) -> ShotGenerator:
    impl = config.settings.adapters.gen
    if impl == "fake":
        from .fake import FakeGenerator

        return FakeGenerator()
    raise NotImplementedError(f"adapters.gen: {impl} 还没有实现（供应商未定），现在请用 fake")
