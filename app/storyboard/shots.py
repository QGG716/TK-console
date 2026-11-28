"""第二步：PySceneDetect 找镜头边界，把太短的碎片并入相邻镜头，输出每个镜头的起止时间。"""

from __future__ import annotations

from pathlib import Path

from scenedetect import ContentDetector, detect

# 检测时允许的最短镜头（帧）。设得很小，让快切也能被看见；碎片由 merge_fragments 统一处理。
_DETECT_MIN_FRAMES = 3

Span = tuple[float, float]  # (起, 止)，秒


def detect_cuts(video: Path, threshold: float) -> list[float]:
    """返回切点时间（秒，升序），不含 0 和结尾。threshold 越小越容易切。"""
    scenes = detect(str(video), ContentDetector(threshold=threshold, min_scene_len=_DETECT_MIN_FRAMES))
    return [round(start.seconds, 3) for start, _end in scenes[1:]]


def spans_from_cuts(cuts: list[float], duration: float) -> list[Span]:
    points = [0.0, *[c for c in sorted(cuts) if 0 < c < duration], round(duration, 3)]
    return [(points[i], points[i + 1]) for i in range(len(points) - 1)]


def merge_fragments(spans: list[Span], min_sec: float) -> list[Span]:
    """短于 min_sec 的碎片并入相邻镜头：有前一个就并入前一个，开头的碎片并入后一个。"""
    limit = min_sec - 1e-6  # 刚好等于下限的不算碎片（留一点余量给浮点误差）
    merged: list[Span] = []
    for start, end in spans:
        if merged and end - start < limit:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    # 开头的碎片（前面没有镜头可并）并入后一个
    while len(merged) > 1 and merged[0][1] - merged[0][0] < limit:
        merged[1] = (merged[0][0], merged[1][1])
        merged.pop(0)
    return merged


def detect_shots(video: Path, duration: float, *, threshold: float, min_sec: float) -> list[Span]:
    """在 30fps 代理文件上检测镜头。没有切点时整条视频算一个镜头。"""
    return merge_fragments(spans_from_cuts(detect_cuts(video, threshold), duration), min_sec)
