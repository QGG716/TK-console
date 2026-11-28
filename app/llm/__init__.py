"""模型调用与结构化输出。用哪个实现由 config/settings.yaml 的 adapters.llm 决定。"""

from __future__ import annotations

from app.config import AppConfig

from .base import LLMClient, LLMError

__all__ = ["LLMClient", "LLMError", "get_llm"]


def get_llm(config: AppConfig) -> LLMClient:
    impl = config.settings.adapters.llm
    if impl == "fake":
        from .fake import FakeLLM

        return FakeLLM()
    raise NotImplementedError(f"adapters.llm: {impl} 要到 M1 才实现，现在请用 fake")
