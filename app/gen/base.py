"""AI 生成镜头适配层的接口。

只用于不出现产品的辅助镜头（空镜、转场、氛围画面）。占比上限和“产品出镜的缺口只能补拍”
由规划器在调用之前把关（M2），这里只管按描述生成一段视频。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class GenError(Exception):
    """生成失败。"""


class ShotGenerator(ABC):
    @abstractmethod
    def generate(
        self, prompt: str, duration: float, out_path: Path, *, size: tuple[int, int] = (1080, 1920)
    ) -> Path:
        """按描述生成一段 duration 秒的视频写到 out_path，返回 out_path。"""
