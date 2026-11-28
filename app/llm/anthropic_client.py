"""模型适配层的真实现：Anthropic API，发图片加文本，按给定的 pydantic 结构拿回结果。

用结构化输出（output_config.format）要求按 JSON 结构返回，再用 pydantic 校验；校验不过或被截断时重试一次。
限流和服务端错误由 SDK 自己按退避重试，这里不重复做。密钥由调用方从 .env 读出后传入。
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import anthropic
import pydantic

from .base import LLMClient, LLMError, T

log = logging.getLogger("llm")

MAX_TOKENS = 16000
ATTEMPTS = 2  # 第一次 + 重试一次

_MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def _image_block(path: Path) -> dict[str, Any]:
    media_type = _MEDIA_TYPES.get(path.suffix.lower())
    if media_type is None:
        raise LLMError(f"不支持的图片格式：{path.name}")
    data = base64.standard_b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


class AnthropicLLM(LLMClient):
    def __init__(self, api_key: str, default_model: str, client: Any | None = None) -> None:
        self._default_model = default_model
        self._client = client or anthropic.Anthropic(api_key=api_key)

    def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        images: Sequence[Path] = (),
        model: str | None = None,
    ) -> T:
        content: list[dict[str, Any]] = [_image_block(Path(p)) for p in images]
        content.append({"type": "text", "text": prompt})
        model = model or self._default_model

        output_format = {"type": "json_schema", "schema": anthropic.transform_schema(schema)}

        problem = ""
        for attempt in range(1, ATTEMPTS + 1):
            try:
                response = self._client.messages.create(
                    model=model,
                    max_tokens=MAX_TOKENS,
                    system=system,
                    messages=[{"role": "user", "content": content}],
                    output_config={"format": output_format},
                )
            except anthropic.AuthenticationError as exc:
                raise LLMError("Anthropic API 密钥无效，请检查 .env 里的 ANTHROPIC_API_KEY") from exc
            except anthropic.PermissionDeniedError as exc:
                raise LLMError(f"这个密钥没有权限使用模型 {model}") from exc
            except anthropic.NotFoundError as exc:
                raise LLMError(f"找不到模型 {model}，请检查 config/settings.yaml 的 llm.model") from exc
            except anthropic.BadRequestError as exc:
                raise LLMError(f"请求被拒绝：{exc.message}") from exc
            except anthropic.RateLimitError as exc:
                raise LLMError("模型接口限流，稍后再试") from exc
            except anthropic.APIStatusError as exc:
                raise LLMError(f"模型接口出错（HTTP {exc.status_code}）") from exc
            except anthropic.APIConnectionError as exc:
                raise LLMError("连不上模型接口，请检查网络") from exc

            # 先看为什么停下，再读内容
            if response.stop_reason == "refusal":
                raise LLMError("模型拒绝了这次请求")
            if response.stop_reason == "max_tokens":
                problem = "输出被截断"
            else:
                text = next((block.text for block in response.content if block.type == "text"), "")
                try:
                    return schema.model_validate_json(text)
                except pydantic.ValidationError as exc:
                    problem = f"返回的内容不符合要求的结构（{exc.error_count()} 处）"
            log.warning("模型调用第 %s/%s 次没拿到合格结果：%s", attempt, ATTEMPTS, problem)

        raise LLMError(f"模型两次都没有返回合格的结果：{problem}")
