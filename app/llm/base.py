"""模型适配层的接口：发文本（可带图片），按给定的 pydantic 结构拿回结果。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    """模型调用失败，或返回的内容校验不过。"""


class LLMClient(ABC):
    @abstractmethod
    def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        images: Sequence[Path] = (),
        model: str | None = None,
    ) -> T:
        """按 schema 返回一个校验过的对象。model 不传就用配置里的默认模型。"""
