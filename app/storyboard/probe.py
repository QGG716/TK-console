"""第一步：ffprobe 读元数据，转一份 30fps 的代理文件。

后面的切镜头、抽帧、转写都在代理文件上做：帧率固定，时间和帧号能一一对应。
"""

from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path

from pydantic import BaseModel

PROXY_FPS = 30
PROXY_SHORT_SIDE = 720  # 代理文件短边上限：够模型看清画面文字，又不至于太大


class VideoError(Exception):
    """文件不是能处理的视频，或 ffmpeg 处理失败。消息面向使用者。"""


class VideoMeta(BaseModel):
    duration: float  # 秒
    width: int
    height: int
    fps: float
    has_audio: bool
    video_codec: str


def run_ffmpeg(cmd: list[str], what: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """跑一条 ffmpeg / ffprobe 命令。cwd 用于滤镜参数里要写相对文件名的场合（省去路径转义）。"""
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, cwd=cwd)
    except FileNotFoundError as exc:
        raise VideoError(f"找不到 {cmd[0]}，请先安装 ffmpeg") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()[-3:]
        raise VideoError(f"{what}失败：{' | '.join(detail)}") from exc


def probe(path: Path) -> VideoMeta:
    if not path.is_file():
        raise VideoError(f"找不到文件 {path.name}")
    result = run_ffmpeg(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        "读取视频信息",
    )
    info = json.loads(result.stdout)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise VideoError(f"{path.name} 里没有视频画面")

    duration = float(info.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise VideoError(f"读不出 {path.name} 的时长")

    rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1"
    try:
        fps = float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        fps = 0.0

    width, height = int(video["width"]), int(video["height"])
    # 手机竖拍的视频常常是横着存、再带一个旋转标记
    rotation = 0
    for side_data in video.get("side_data_list", []):
        rotation = int(side_data.get("rotation", rotation))
    rotation = int(video.get("tags", {}).get("rotate", rotation))
    if abs(rotation) % 180 == 90:
        width, height = height, width

    return VideoMeta(
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        has_audio=any(s.get("codec_type") == "audio" for s in streams),
        video_codec=video.get("codec_name", ""),
    )


def make_proxy(src: Path, dst: Path) -> VideoMeta:
    """转成固定 30fps 的 H.264 代理文件（短边不超过 720，保留音轨），返回代理文件的元数据。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    scale = (
        f"scale='if(gt(iw,ih),-2,min({PROXY_SHORT_SIDE},iw))':'if(gt(iw,ih),min({PROXY_SHORT_SIDE},ih),-2)'"
    )
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"{scale},fps={PROXY_FPS},format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", str(PROXY_FPS),
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(dst),
    ]  # fmt: skip
    run_ffmpeg(cmd, "转代理文件")
    return probe(dst)
