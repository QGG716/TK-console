"""合成：按 edit_plan.json 把素材剪成一条 1080×1920、30fps、H.264 + AAC 的成片。

这一步只读 edit_plan.json 和项目目录里的文件（assets/、gen/、vo/），不读参考视频。

步骤：
1. 每个镜头单独剪一段：取入出点、变速、裁成 9:16、缩放到 1080×1920、固定 30fps；
   没有音轨的素材补一条静音，保证每段都有画面和声音。
2. 统一色调：量出每段的平均亮度和饱和度，往全片的平均值小幅拉齐（只做小幅修正，不是调色）。
3. 拼接；有口播录音时把素材原声压低、叠上录音，没有录音就保留素材原声。
4. 响度归一（先量再调，两遍），烧字幕，导出。

字幕排在安全区里（四边留出 TikTok 界面挡住的部分），由这里自己断行，质检按同一套排版核对。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

from app.config import RemakeSettings, SafeMargin
from app.storyboard.probe import VideoError, probe, run_ffmpeg

from .schema import EditPlan, TimelineItem

OUT_W, OUT_H, OUT_FPS = 1080, 1920, 30
AUDIO_RATE = 48000
X264_PRESET = "medium"  # 成片的编码速度档；测试里会换成更快的
X264_CRF = 18
CLIP_PRESET = "veryfast"  # 中间文件（每个镜头一段）的编码速度档，画质由下面的 CRF 保证
CLIP_CRF = 14

FONT_QUERY = "DejaVu Sans:bold"  # 交给 fontconfig 找；系统自带，英文字幕够用
FONT_SIZE = 64
OUTLINE = 4
LINE_HEIGHT = 1.18  # 行高与字号的比
MAX_LINES = 3

BED_VOLUME = 0.15  # 有口播录音时素材原声保留多少
TRUE_PEAK = -1.5
LOUDNESS_RANGE = 11
SILENCE_LUFS = -60.0  # 低于它当作没有声音，不做响度归一

# 统一色调时每段最多修正多少
_MAX_BRIGHTNESS = 0.06
_MAX_SATURATION = 0.15


@dataclass
class Cue:
    """一条字幕：出现在成片的哪段时间，断成了哪几行，排版后是否落在安全区内。"""

    shot: int
    start: float
    end: float
    lines: list[str]
    width: float  # 最宽一行的像素宽度（含描边）
    fits: bool

    @property
    def text(self) -> str:
        return " ".join(self.lines)


@dataclass
class RenderResult:
    path: Path
    duration: float
    cues: list[Cue] = field(default_factory=list)
    voiceover_overrun: float = 0.0  # 录音比成片长出多少秒（长出的部分被截掉了）
    graded: int = 0  # 有几段做了色调修正


# ── 字幕排版 ──


@lru_cache(maxsize=1)
def subtitle_font() -> tuple[str, Path]:
    """字幕字体的 (字体名, 文件路径)。"""
    try:
        result = subprocess.run(
            ["fc-match", "-f", "%{family[0]}|%{file}", FONT_QUERY], check=True, capture_output=True, text=True
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        raise VideoError("找不到字幕字体：这台电脑上没有 fontconfig（fc-match）") from exc
    family, _, file = result.stdout.strip().partition("|")
    if not file or not Path(file).is_file():
        raise VideoError("找不到字幕字体")
    return family, Path(file)


@lru_cache(maxsize=1)
def _measuring_font() -> ImageFont.FreeTypeFont:
    # libass 的字号指的是“上沿到下沿”的高度，比排版里通常说的字号小一圈，按比例换算后再量宽度
    _family, path = subtitle_font()
    ascent, descent = ImageFont.truetype(str(path), FONT_SIZE).getmetrics()
    return ImageFont.truetype(str(path), max(1, round(FONT_SIZE * FONT_SIZE / (ascent + descent))))


def text_width(text: str) -> float:
    return _measuring_font().getlength(text) + 2 * OUTLINE


def wrap(text: str, max_width: float) -> list[str]:
    """按词断行，每行尽量不超过 max_width。单个词就超宽时它独占一行（由调用方判为不合格）。"""
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and text_width(candidate) > max_width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def clip_frames(item: TimelineItem) -> int:
    """一个镜头在成片里占几帧。"""
    return max(1, round(item.duration * OUT_FPS))


def layout_subtitles(plan: EditPlan, margin: SafeMargin) -> list[Cue]:
    """把时间线上的字幕排好：时间、断行、是否在安全区内。合成和质检都用它。"""
    box_width = OUT_W - margin.left - margin.right
    box_height = OUT_H - margin.top - margin.bottom
    cues, frame = [], 0
    for item in plan.timeline:
        frames = clip_frames(item)
        text = " ".join(item.text.split())
        if text:
            lines = wrap(text, box_width)
            width = max(text_width(line) for line in lines)
            height = len(lines) * FONT_SIZE * LINE_HEIGHT
            cues.append(
                Cue(
                    shot=item.shot,
                    start=frame / OUT_FPS,
                    end=(frame + frames) / OUT_FPS,
                    lines=lines,
                    width=width,
                    fits=width <= box_width and len(lines) <= MAX_LINES and height <= box_height,
                )
            )
        frame += frames
    return cues


def _ass_time(seconds: float) -> str:
    cs = round(seconds * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "/").replace("{", "(").replace("}", ")")


def write_ass(cues: list[Cue], margin: SafeMargin, path: Path) -> None:
    family, _file = subtitle_font()
    style = (
        f"Style: Default,{family},{FONT_SIZE},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,{OUTLINE},1,2,{margin.left},{margin.right},{margin.bottom},1"
    )
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {OUT_W}",
        f"PlayResY: {OUT_H}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        style,
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for cue in cues:
        text = "\\N".join(_ass_escape(line) for line in cue.lines)
        lines.append(f"Dialogue: 0,{_ass_time(cue.start)},{_ass_time(cue.end)},Default,,0,0,0,,{text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── 裁切 ──


def crop_filter(width: int, height: int, crop: str) -> str | None:
    """把 width×height 的画面裁成 9:16 的 ffmpeg crop 滤镜；本来就是 9:16 时返回 None。"""
    position = crop.rsplit("-", 1)[-1]
    target = OUT_W / OUT_H
    if abs(width / height - target) < 0.005:
        return None
    if width / height > target:  # 比 9:16 宽：左右裁掉
        new_width = min(width, int(height * target) // 2 * 2)
        x = {"left": 0, "right": width - new_width}.get(position, (width - new_width) // 2)
        return f"crop={new_width}:{height}:{x}:0"
    new_height = min(height, int(width / target) // 2 * 2)  # 比 9:16 高：上下裁掉
    y = {"top": 0, "bottom": height - new_height}.get(position, (height - new_height) // 2)
    return f"crop={width}:{new_height}:0:{y}"


# ── 色调 ──


def _color_stats(source: Path, start: float, length: float) -> tuple[float, float] | None:
    """一段素材的平均亮度和平均饱和度（0–255）。量不出来返回 None。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.3f}", "-t", f"{length:.3f}",
        "-i", str(source), "-an",
        "-vf", "fps=2,scale=160:-2,signalstats,metadata=mode=print:file=-",
        "-f", "null", "-",
    ]  # fmt: skip
    output = run_ffmpeg(cmd, "分析素材色调").stdout
    luma = [float(v) for v in re.findall(r"signalstats\.YAVG=([\d.]+)", output)]
    saturation = [float(v) for v in re.findall(r"signalstats\.SATAVG=([\d.]+)", output)]
    if not luma or not saturation:
        return None
    return sum(luma) / len(luma), sum(saturation) / len(saturation)


def grade_filters(stats: list[tuple[float, float] | None], weights: list[float]) -> list[str | None]:
    """按每段的亮度和饱和度，算出往全片平均值拉齐的 eq 滤镜；差得不多的段不动。"""
    known = [(s, w) for s, w in zip(stats, weights) if s is not None]
    total = sum(w for _s, w in known)
    if len(known) < 2 or total <= 0:
        return [None] * len(stats)
    target_luma = sum(s[0] * w for s, w in known) / total
    target_saturation = sum(s[1] * w for s, w in known) / total

    filters: list[str | None] = []
    for stat in stats:
        if stat is None:
            filters.append(None)
            continue
        brightness = max(-_MAX_BRIGHTNESS, min(_MAX_BRIGHTNESS, (target_luma - stat[0]) / 255))
        saturation = 1.0
        if stat[1] > 2 and target_saturation > 2:
            saturation = max(1 - _MAX_SATURATION, min(1 + _MAX_SATURATION, target_saturation / stat[1]))
        if abs(brightness) < 0.01 and abs(saturation - 1) < 0.03:
            filters.append(None)
        else:
            filters.append(f"eq=brightness={brightness:.3f}:saturation={saturation:.3f}")
    return filters


# ── 声音 ──


def audio_duration(path: Path) -> float:
    result = run_ffmpeg(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)], "读取录音信息"
    )
    try:
        return float(json.loads(result.stdout)["format"]["duration"])
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        raise VideoError(f"读不出 {path.name} 的时长，它可能不是音频文件") from exc


def measure_loudness(media: Path, target: float) -> dict[str, float] | None:
    """用 loudnorm 量一遍响度，返回它报告的各项数值；基本没有声音时返回 None。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(media), "-vn",
        "-af", f"loudnorm=I={target}:TP={TRUE_PEAK}:LRA={LOUDNESS_RANGE}:print_format=json",
        "-f", "null", "-",
    ]  # fmt: skip
    stderr = run_ffmpeg(cmd, "测量响度").stderr
    start, end = stderr.rfind("{"), stderr.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        raw = json.loads(stderr[start : end + 1])
        values = {key: float(raw[key]) for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (KeyError, ValueError, json.JSONDecodeError):
        return None
    if values["input_i"] == float("-inf") or values["input_i"] < SILENCE_LUFS:
        return None
    return values


# loudnorm 在峰值余量不够、没法整体调音量时会改成动态处理，并把采样率升到 192kHz；
# 后面必须把采样率和声道布局都明确写回来，否则 ffmpeg 协商不出格式，导出会失败。
_AUDIO_OUT = f"aresample={AUDIO_RATE},aformat=channel_layouts=stereo"


def _loudnorm_filter(measured: dict[str, float], target: float) -> str:
    return (
        f"loudnorm=I={target}:TP={TRUE_PEAK}:LRA={LOUDNESS_RANGE}"
        f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
        f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
        f":offset={measured['target_offset']}:linear=true,{_AUDIO_OUT}"
    )


# ── 合成 ──


def _inside(directory: Path, relative: str) -> Path:
    path = (directory / relative).resolve()
    if directory.resolve() not in path.parents or not path.is_file():
        raise VideoError(f"找不到规划里引用的文件 {relative}")
    return path


def _cut_clip(source: Path, item: TimelineItem, grade: str | None, out: Path) -> None:
    meta = probe(source)
    frames = clip_frames(item)
    length = item.out_point - item.in_point

    video = [f"setpts=(PTS-STARTPTS)/{item.speed:.4f}"]
    crop = crop_filter(meta.width, meta.height, item.crop)
    if crop:
        video.append(crop)
    # 末尾多垫一秒静止画面，保证素材差一两帧时也剪得出足够的帧数；多出来的由 -t 截掉
    video += [f"scale={OUT_W}:{OUT_H}:flags=lanczos", "setsar=1", f"fps={OUT_FPS}", "tpad=stop_mode=clone:stop_duration=1"]
    if grade:
        video.append(grade)
    video.append("format=yuv420p")

    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{item.in_point:.3f}", "-t", f"{length:.3f}", "-i", str(source)]
    if meta.has_audio:
        audio = f"atempo={item.speed:.4f},aresample={AUDIO_RATE},aformat=channel_layouts=stereo,apad"
        cmd += ["-map", "0:v:0", "-map", "0:a:0", "-af", audio]
    else:
        cmd += ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo", "-map", "0:v:0", "-map", "1:a:0"]
    cmd += [
        "-vf", ",".join(video),
        "-t", f"{frames / OUT_FPS:.4f}",
        "-c:v", "libx264", "-preset", CLIP_PRESET, "-crf", str(CLIP_CRF),
        "-c:a", "pcm_s16le", "-ar", str(AUDIO_RATE), "-ac", "2",
        str(out),
    ]  # fmt: skip
    run_ffmpeg(cmd, f"剪镜头 {item.shot}")


def render(
    plan: EditPlan,
    directory: Path,
    out_path: Path,
    settings: RemakeSettings,
    progress: Callable[[float, str], None] = lambda fraction, stage: None,
) -> RenderResult:
    """按规划合成一条成片写到 out_path。时间线为空时抛 VideoError。"""
    if not plan.timeline:
        raise VideoError("规划里没有任何镜头，合成不了")

    work = directory / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    sources = [_inside(directory, item.asset) for item in plan.timeline]
    total = len(plan.timeline)

    progress(0.0, "分析素材色调")
    stats = [
        _color_stats(source, item.in_point, item.out_point - item.in_point)
        for source, item in zip(sources, plan.timeline)
    ]
    grades = grade_filters(stats, [item.duration for item in plan.timeline])

    names = []
    for i, (source, item, grade) in enumerate(zip(sources, plan.timeline, grades), start=1):
        progress(0.05 + 0.55 * (i - 1) / total, f"剪镜头 {i}/{total}")
        name = f"clip_{i:02d}.mkv"
        _cut_clip(source, item, grade, work / name)
        names.append(name)
    (work / "concat.txt").write_text("".join(f"file '{name}'\n" for name in names), encoding="utf-8")
    duration = sum(clip_frames(item) for item in plan.timeline) / OUT_FPS

    progress(0.62, "混音")
    concat = ["-f", "concat", "-safe", "0", "-i", "concat.txt"]
    overrun = 0.0
    if plan.audio.voiceover:
        voice = _inside(directory, plan.audio.voiceover)
        overrun = max(0.0, audio_duration(voice) - duration)
        mix = (
            f"[0:a]volume={BED_VOLUME}[bed];"
            f"[1:a]aresample={AUDIO_RATE},aformat=channel_layouts=stereo[vo];"
            "[bed][vo]amix=inputs=2:duration=first:normalize=0[a]"
        )
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *concat, "-i", str(voice), "-filter_complex", mix, "-map", "[a]"]
    else:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", *concat, "-map", "0:a:0"]
    run_ffmpeg([*cmd, "-vn", "-c:a", "pcm_s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "mix.wav"], "混音", cwd=work)

    progress(0.68, "响度归一")
    measured = measure_loudness(work / "mix.wav", settings.loudness_lufs)
    audio_chain = _loudnorm_filter(measured, settings.loudness_lufs) if measured else _AUDIO_OUT

    progress(0.72, "烧字幕并导出")
    cues = layout_subtitles(plan, settings.safe_margin)
    if cues:
        write_ass(cues, settings.safe_margin, work / "subs.ass")
    video_chain = "ass=subs.ass" if cues else "null"
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error", *concat, "-i", "mix.wav",
        "-filter_complex", f"[0:v]{video_chain}[v];[1:a]{audio_chain}[a]",
        "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-preset", X264_PRESET, "-crf", str(X264_CRF), "-pix_fmt", "yuv420p", "-r", str(OUT_FPS),
        "-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE),
        "-t", f"{duration:.4f}", "-movflags", "+faststart",
        str(out_path.resolve()),
    ]  # fmt: skip
    run_ffmpeg(cmd, "导出成片", cwd=work)

    shutil.rmtree(work, ignore_errors=True)
    progress(1.0, "合成完成")
    return RenderResult(
        path=out_path,
        duration=duration,
        cues=cues,
        voiceover_overrun=overrun,
        graded=sum(1 for grade in grades if grade),
    )
