"""不联网的假生成器：用 ffmpeg 合成一段纯色画面加静音音轨，时长和尺寸与要求一致。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from .base import GenError, ShotGenerator


class FakeGenerator(ShotGenerator):
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(
        self, prompt: str, duration: float, out_path: Path, *, size: tuple[int, int] = (1080, 1920)
    ) -> Path:
        self.prompts.append(prompt)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        width, height = size
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=0x2f4858:s={width}x{height}:r=30",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{duration:.3f}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            str(out_path),
        ]  # fmt: skip
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except FileNotFoundError as exc:
            raise GenError("找不到 ffmpeg") from exc
        except subprocess.CalledProcessError as exc:
            raise GenError(f"ffmpeg 生成失败：{exc.stderr.strip()[-500:]}") from exc
        return out_path
