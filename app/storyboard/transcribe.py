"""第四步：faster-whisper 出词级时间戳，写 transcript.json，并把台词按时间归到镜头。

没有音轨、或音轨基本是静音时直接返回空结果，不加载模型，也不报错。
首次真正转写时 faster-whisper 会把模型下载到本机缓存（small 约 460 MB）。
"""

from __future__ import annotations

import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel

from .probe import VideoError, VideoMeta, run_ffmpeg
from .shots import Span

SILENCE_DB = -50.0  # 整条音轨的最大音量低于它就当作没有声音
WHISPER_SAMPLE_RATE = 16000


class Word(BaseModel):
    start: float
    end: float
    text: str


class Transcript(BaseModel):
    language: str | None = None
    words: list[Word] = []

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


class Transcriber(Protocol):
    def transcribe(self, media: Path) -> Transcript: ...


@lru_cache(maxsize=2)
def _load_model(size: str, device: str):
    from faster_whisper import WhisperModel  # 导入较慢，用到时才加载

    return WhisperModel(size, device=device, compute_type="int8" if device == "cpu" else "float16")


def load_audio(media: Path):
    """用系统的 ffmpeg 把音轨解成 16kHz 单声道的浮点数组。

    不走 faster-whisper 自带的解码：它依赖的 PyAV 接口在新版本里变了（1.2.1 配 PyAV 19 会报错）。
    """
    import numpy as np

    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(media), "-vn", "-ac", "1",
           "-ar", str(WHISPER_SAMPLE_RATE), "-f", "f32le", "-"]  # fmt: skip
    try:
        result = subprocess.run(cmd, check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip().splitlines()[-1:]
        raise VideoError(f"解码音轨失败：{' '.join(detail)}") from exc
    return np.frombuffer(result.stdout, dtype=np.float32)


class WhisperTranscriber:
    def __init__(self, model_size: str, device: str) -> None:
        self.model_size = model_size
        self.device = device

    def transcribe(self, media: Path) -> Transcript:
        model = _load_model(self.model_size, self.device)
        segments, info = model.transcribe(load_audio(media), word_timestamps=True, vad_filter=True)
        words = [
            Word(start=round(w.start, 3), end=round(w.end, 3), text=w.word.strip())
            for segment in segments
            for w in (segment.words or [])
            if w.word.strip()
        ]
        return Transcript(language=info.language if words else None, words=words)


def max_volume_db(media: Path) -> float | None:
    """整条音轨的最大音量（dB）。读不出来返回 None。"""
    result = run_ffmpeg(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(media), "-vn", "-af", "volumedetect", "-f", "null", "-"],
        "检测音量",
    )
    match = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", result.stderr)
    if not match:
        return None
    return float("-inf") if match.group(1) == "-inf" else float(match.group(1))


def transcribe_video(media: Path, meta: VideoMeta, transcriber: Transcriber, out_json: Path) -> Transcript:
    """转写并写 transcript.json。没有人声时写一份空的。"""
    transcript = Transcript()
    if meta.has_audio:
        volume = max_volume_db(media)
        if volume is None or volume > SILENCE_DB:
            transcript = transcriber.transcribe(media)
    out_json.write_text(transcript.model_dump_json(indent=2), encoding="utf-8")
    return transcript


def speech_by_shot(words: list[Word], spans: list[Span]) -> list[str]:
    """按每个词的中点时间把台词归到镜头，返回与 spans 等长的台词列表。"""
    texts: list[list[str]] = [[] for _ in spans]
    for word in words:
        middle = (word.start + word.end) / 2
        for i, (start, end) in enumerate(spans):
            is_last = i == len(spans) - 1
            if start <= middle < end or (is_last and middle >= start):
                texts[i].append(word.text)
                break
    return [" ".join(parts) for parts in texts]
