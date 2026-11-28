"""用 ffmpeg 把几段不同画面拼成一条已知切点的测试视频，切点时间写在同名 JSON 里。

也可以直接运行，生成一条样片看看：
    uv run python -m tests.fixtures.make_video /tmp/sample.mp4
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

# 每段的画面：ffmpeg lavfi 源。{size}、{fps} 会被替换。相邻两段要差别明显。
# 注意 blue 和 green 不要相邻：两个纯色亮度、饱和度接近，画面差异分只有约 20，
# 低于切镜头的默认阈值 27，会被当成同一个镜头（真实镜头切换的差异远大于此）。
SCENES = {
    "red": "color=c=0xc0392b:s={size}:r={fps}",
    "blue": "color=c=0x2471a3:s={size}:r={fps}",
    "green": "color=c=0x1e8449:s={size}:r={fps}",
    "yellow": "color=c=0xf1c40f:s={size}:r={fps}",
    "white": "color=c=0xf4f6f7:s={size}:r={fps}",
    "bars": "smptebars=s={size}:r={fps}",
    "pattern": "testsrc2=s={size}:r={fps}",  # 有持续运动的画面，不应被误判成切镜头
    "fractal": "mandelbrot=s={size}:r={fps}",
    # 下面这些给翻拍的测试当“实拍素材”用，画面和上面的互不相像
    "gradients": "gradients=s={size}:r={fps}:seed=1",
    "gradients2": "gradients=s={size}:r={fps}:seed=7:x0=0:y0=0:x1=100:y1=900",
    "rgb": "rgbtestsrc=s={size}:r={fps}",
    "yuv": "yuvtestsrc=s={size}:r={fps}",
    "testsrc": "testsrc=s={size}:r={fps}",
    "cells": "cellauto=s={size}:r={fps}:rule=110",
    "life": "life=s={size}:r={fps}:ratio=0.3:seed=3:mold=8:life_color=0xe67e22:death_color=0x34495e",
    "magenta": "color=c=0x8e44ad:s={size}:r={fps}",
    "cyan": "color=c=0x1abc9c:s={size}:r={fps}",
    "orange": "color=c=0xd35400:s={size}:r={fps}",
}

DEFAULT_SEGMENTS = [("red", 2.0), ("pattern", 3.0), ("blue", 1.5), ("bars", 2.5), ("green", 2.0)]


def make_test_video(
    out_path: Path,
    segments: list[tuple[str, float]] | None = None,
    *,
    size: tuple[int, int] = (540, 960),
    fps: int = 30,
    audio: str | None = "silence",
) -> dict:
    """生成视频并返回 {"cuts": [...], "duration": ..., "segments": [...]}，同时写到同名 .json。

    segments: [(画面名, 秒数), ...]，画面名见 SCENES。
    audio: None 没有音轨；"silence" 静音音轨；"tone" 一个 440Hz 的持续音（不是人声）。
    """
    segments = segments or DEFAULT_SEGMENTS
    out_path.parent.mkdir(parents=True, exist_ok=True)
    size_str = f"{size[0]}x{size[1]}"

    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for scene, seconds in segments:
        cmd += ["-f", "lavfi", "-t", f"{seconds:.4f}", "-i", SCENES[scene].format(size=size_str, fps=fps)]
    total = sum(seconds for _, seconds in segments)

    n = len(segments)
    filter_complex = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
    maps = ["-map", "[v]"]
    if audio is not None:
        source = "anullsrc=r=44100:cl=stereo" if audio == "silence" else "sine=frequency=440:sample_rate=44100"
        cmd += ["-f", "lavfi", "-t", f"{total:.4f}", "-i", source]
        maps += ["-map", f"{n}:a", "-c:a", "aac"]

    cmd += ["-filter_complex", filter_complex, *maps]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", str(fps), str(out_path)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)

    cuts, t = [], 0.0
    for _, seconds in segments[:-1]:
        t += seconds
        cuts.append(round(t, 4))
    info = {
        "cuts": cuts,
        "duration": round(total, 4),
        "fps": fps,
        "size": list(size),
        "segments": [{"scene": scene, "seconds": seconds} for scene, seconds in segments],
    }
    out_path.with_suffix(".json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    return info


if __name__ == "__main__":
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "sample.mp4")
    print(json.dumps(make_test_video(target), indent=2))
