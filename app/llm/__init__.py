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
    if impl == "anthropic":
        from .anthropic_client import AnthropicLLM

        key = config.secrets.anthropic_api_key  # 配置校验已保证填了
        return AnthropicLLM(api_key=key.get_secret_value(), default_model=config.settings.llm.model)
    raise NotImplementedError(f"adapters.llm: {impl} 还没有实现")
