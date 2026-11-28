"""第三步：每个镜头抽首、中、尾 3 帧，存到 frames/。

文件按时间命名（f_0012345.jpg 表示第 12.345 秒），不按镜头序号命名：
合并、拆分镜头后新版本的分镜可以和旧版本共用同一个 frames/ 目录。
"""

from __future__ import annotations

from pathlib import Path

import cv2

from .probe import PROXY_FPS, VideoError
from .shots import Span

_JPEG_QUALITY = 88


def frame_name(seconds: float) -> str:
    return f"f_{round(seconds * 1000):07d}.jpg"


def pick_frame_numbers(start: float, end: float, total_frames: int | None = None) -> list[int]:
    """一个镜头的首、中、尾三帧的帧号。首尾各往里收一两帧，避开切换瞬间的混合画面。"""
    first = round(start * PROXY_FPS)
    count = max(1, round(end * PROXY_FPS) - first)
    margin = min(2, (count - 1) // 4)
    picks = [first + margin, first + count // 2, first + count - 1 - margin]
    if total_frames:
        picks = [min(max(n, 0), total_frames - 1) for n in picks]
    return picks


def extract_frames(proxy: Path, spans: list[Span], frames_dir: Path) -> list[list[str]]:
    """给每个镜头抽 3 帧，返回每个镜头的文件名列表。已经存在的帧不重复抽。"""
    frames_dir.mkdir(parents=True, exist_ok=True)
    capture = cv2.VideoCapture(str(proxy))
    if not capture.isOpened():
        raise VideoError(f"打不开 {proxy.name}")
    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT)) or None
        result: list[list[str]] = []
        for start, end in spans:
            names = []
            for number in pick_frame_numbers(start, end, total):
                name = frame_name(number / PROXY_FPS)
                target = frames_dir / name
                if not target.exists():
                    capture.set(cv2.CAP_PROP_POS_FRAMES, number)
                    ok, image = capture.read()
                    if not ok:
                        raise VideoError(f"抽不出第 {number / PROXY_FPS:.2f} 秒的画面")
                    cv2.imwrite(str(target), image, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
                names.append(name)
            result.append(names)
        return result
    finally:
        capture.release()
