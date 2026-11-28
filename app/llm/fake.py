"""不联网的假模型：按 schema 的字段类型填占位值，保证能通过校验。

测试里可以传 responder 来指定返回内容；每次调用都记在 calls 里，方便断言提示词。
"""

from __future__ import annotations

import types
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Union, get_args, get_origin

from pydantic import BaseModel

from .base import LLMClient, T


@dataclass
class FakeCall:
    system: str
    prompt: str
    schema: type[BaseModel]
    images: tuple[Path, ...]
    model: str | None


def _placeholder(annotation: Any, name: str) -> Any:
    origin = get_origin(annotation)
    if origin is Literal:
        return get_args(annotation)[0]
    if origin in (Union, types.UnionType):
        args = get_args(annotation)
        return None if type(None) in args else _placeholder(args[0], name)
    if origin in (list, set, tuple, Sequence):
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type):
        if issubclass(annotation, BaseModel):
            return placeholder_data(annotation)
        if issubclass(annotation, Enum):
            return next(iter(annotation)).value
        if annotation is bool:
            return False
        if annotation is int:
            return 0
        if annotation is float:
            return 0.0
        if annotation is str:
            return f"（假）{name}"
    return None


def placeholder_data(schema: type[BaseModel]) -> dict[str, Any]:
    """给 schema 里每个必填字段一个占位值；有默认值的字段保持默认。"""
    return {
        name: _placeholder(info.annotation, name)
        for name, info in schema.model_fields.items()
        if info.is_required()
    }


# 结构名 → 默认回答。占位值全是 0 和空列表，有些流程在这样的回答下走不出结果（比如打分全是 0 分，
# 一条也收藏不了）。业务模块可以给自己的结构登记一个演示用的回答，没传 responder 时用它。
DEFAULT_RESPONDERS: dict[str, Callable[[FakeCall], dict[str, Any]]] = {}


@dataclass
class FakeLLM(LLMClient):
    responder: Callable[[FakeCall], dict[str, Any] | BaseModel] | None = None
    calls: list[FakeCall] = field(default_factory=list)

    def complete_json(
        self,
        *,
        system: str,
        prompt: str,
        schema: type[T],
        images: Sequence[Path] = (),
        model: str | None = None,
    ) -> T:
        call = FakeCall(system=system, prompt=prompt, schema=schema, images=tuple(images), model=model)
        self.calls.append(call)
        if self.responder:
            data = self.responder(call)
        elif schema.__name__ in DEFAULT_RESPONDERS:
            data = DEFAULT_RESPONDERS[schema.__name__](call)
        else:
            data = placeholder_data(schema)
        return schema.model_validate(data)
