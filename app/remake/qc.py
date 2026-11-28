"""质检：技术项、差异化项、规则项，结果写进 renders.qc_report。

- 技术项：格式与分辨率、时长、响度、黑帧、字幕是否出安全区、AI 镜头占比。
- 差异化项：成片画面与参考视频关键帧的相似度、文案与参考台词的重合度，都要低于阈值。
  整个翻拍流程里只有这里读参考视频的关键帧。
- 规则项：模型对照 config/qc_rules.yaml 逐条检查。模型只看成片的截图、规划和文案，不看参考视频。

每一项的结论：pass 通过 / warn 需要人看一眼 / fail 不通过。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from pydantic import BaseModel, Field

from app.config import QCRule, RemakeSettings
from app.db.models import AssetSegment
from app.llm import LLMClient
from app.storyboard.probe import probe, run_ffmpeg

from .gaps import ai_ratio
from .render import OUT_FPS, OUT_H, OUT_W, Cue, clip_frames, measure_loudness
from .schema import ORIGIN_AI, CopyDoc, EditPlan

PASS, WARN, FAIL = "pass", "warn", "fail"

LOUDNESS_TOLERANCE = 2.0  # 实测响度与目标差多少 LU 以内算合格
BLACK_MIN_SEC = 0.5  # 连续黑这么久才算黑帧
MAX_HASH_FRAMES = 120  # 成片最多抽多少帧去比对
RULE_FRAMES = 8  # 发给模型看的成片截图数

_DEAD_ZONE_REL = 0.02  # 低频分量的幅度不到最大分量的这个比例就当作 0
_DEAD_ZONE_ABS = 2.0
_MIN_ACTIVE = 4  # 有内容的分量少于这个数，就当作没有可比的内容
_FLAT_COLOR_RANGE = 60.0  # 两个纯色画面的颜色差多少算完全不像
_TOP_PART = 0.6  # 另外单独比对画面的上面这一部分，避开字幕


class Check(BaseModel):
    id: str
    name: str
    status: Literal["pass", "warn", "fail"]
    detail: str = ""


class QCReport(BaseModel):
    passed: bool = False  # 没有任何一项 fail
    blocking: bool = False  # 差异化项不通过：不能点通过，只能打回重做
    technical: list[Check] = []
    differentiation: list[Check] = []
    rules: list[Check] = []
    ai_used: bool = False
    ai_shots: list[int] = []
    ai_ratio: float = 0.0

    @property
    def failed(self) -> list[Check]:
        return [c for c in (*self.technical, *self.differentiation, *self.rules) if c.status == FAIL]


# ── 技术项 ──


def black_intervals(video: Path) -> list[tuple[float, float]]:
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(video), "-an",
        "-vf", f"blackdetect=d={BLACK_MIN_SEC}:pix_th=0.10", "-f", "null", "-",
    ]  # fmt: skip
    stderr = run_ffmpeg(cmd, "检测黑帧").stderr
    return [(float(a), float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", stderr)]


def technical_checks(
    render: Path, plan: EditPlan, cues: list[Cue], settings: RemakeSettings, voiceover_overrun: float = 0.0
) -> list[Check]:
    checks: list[Check] = []
    meta = probe(render)

    problems = []
    if (meta.width, meta.height) != (OUT_W, OUT_H):
        problems.append(f"分辨率是 {meta.width}×{meta.height}")
    if abs(meta.fps - OUT_FPS) > 0.01:
        problems.append(f"帧率是 {meta.fps:.2f}")
    if meta.video_codec != "h264":
        problems.append(f"视频编码是 {meta.video_codec}")
    if not meta.has_audio:
        problems.append("没有音轨")
    checks.append(
        Check(
            id="format",
            name="格式与分辨率",
            status=FAIL if problems else PASS,
            detail="；".join(problems) or f"{OUT_W}×{OUT_H}，{OUT_FPS}fps，H.264 + AAC",
        )
    )

    in_range = settings.duration_min_sec <= meta.duration <= settings.duration_max_sec
    checks.append(
        Check(
            id="duration",
            name="时长",
            status=PASS if in_range else FAIL,
            detail=f"{meta.duration:.1f} 秒"
            + ("" if in_range else f"，要求 {settings.duration_min_sec:g}–{settings.duration_max_sec:g} 秒"),
        )
    )

    measured = measure_loudness(render, settings.loudness_lufs)
    if measured is None:
        checks.append(Check(id="loudness", name="响度", status=WARN, detail="成片基本没有声音（素材没有原声，也没有口播录音）"))
    else:
        off = abs(measured["input_i"] - settings.loudness_lufs)
        checks.append(
            Check(
                id="loudness",
                name="响度",
                status=PASS if off <= LOUDNESS_TOLERANCE else FAIL,
                detail=f"{measured['input_i']:.1f} LUFS，目标 {settings.loudness_lufs:g} LUFS",
            )
        )

    black = black_intervals(render)
    checks.append(
        Check(
            id="black_frames",
            name="黑帧",
            status=FAIL if black else PASS,
            detail="；".join(f"{a:.1f}–{b:.1f} 秒是黑的" for a, b in black) or "没有",
        )
    )

    outside = [cue for cue in cues if not cue.fits]
    if not cues:
        subtitle = Check(id="subtitle_safe_area", name="字幕安全区", status=WARN, detail="这一版没有字幕")
    elif outside:
        subtitle = Check(
            id="subtitle_safe_area",
            name="字幕安全区",
            status=FAIL,
            detail="这些镜头的字幕太长，排不进安全区：" + "、".join(f"镜头 {cue.shot}" for cue in outside),
        )
    else:
        subtitle = Check(id="subtitle_safe_area", name="字幕安全区", status=PASS, detail=f"{len(cues)} 条字幕都在安全区内")
    checks.append(subtitle)

    if voiceover_overrun > 0.3:
        checks.append(
            Check(
                id="voiceover_length",
                name="口播录音长度",
                status=WARN,
                detail=f"录音比成片长 {voiceover_overrun:.1f} 秒，多出的部分被截掉了",
            )
        )

    ratio = ai_ratio(plan)
    checks.append(
        Check(
            id="ai_ratio",
            name="AI 镜头占比",
            status=PASS if ratio <= settings.ai_max_ratio + 1e-9 else FAIL,
            detail=f"{ratio:.0%}，上限 {settings.ai_max_ratio:.0%}" if ratio else "没有用 AI 镜头",
        )
    )
    return checks


# ── 差异化项：画面 ──


@dataclass
class Signature:
    full: np.ndarray  # 整幅画面的感知哈希：63 个低频分量各记 +1 / -1 / 0（0 表示这个分量几乎没有内容）
    top: np.ndarray  # 画面上面一部分的感知哈希
    color: np.ndarray  # 平均颜色（BGR）

    @property
    def flat(self) -> bool:
        """纯色或接近纯色的画面：低频分量几乎全是 0，感知哈希对它没有意义。"""
        return int(np.count_nonzero(self.full)) < _MIN_ACTIVE


def _phash(gray: np.ndarray) -> np.ndarray:
    """感知哈希：缩到 32×32 做 DCT，取低频的 8×8（去掉直流分量），按每个分量的正负记成 +1 / -1。

    幅度很小的分量记 0，比较时不算数。否则纯色画面、只有竖条或横条的画面会有一大片分量
    恰好是 0，两幅毫不相干的画面也会因为“都是 0”而被判成相像。
    """
    small = cv2.resize(gray, (32, 32), interpolation=cv2.INTER_AREA).astype(np.float32)
    low = cv2.dct(small)[:8, :8].flatten()[1:]
    dead_zone = max(_DEAD_ZONE_ABS, _DEAD_ZONE_REL * float(np.abs(low).max()))
    return (np.sign(low) * (np.abs(low) > dead_zone)).astype(np.int8)


def signature(image: np.ndarray) -> Signature:
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    return Signature(
        full=_phash(gray),
        top=_phash(gray[: max(8, int(gray.shape[0] * _TOP_PART))]),
        color=image.reshape(-1, 3).mean(axis=0),
    )


def _agreement(a: np.ndarray, b: np.ndarray) -> float | None:
    """两个哈希在“至少一方有内容”的分量上有多大比例一致。双方都没什么内容时返回 None。"""
    active = (a != 0) | (b != 0)
    count = int(np.count_nonzero(active))
    if count < _MIN_ACTIVE:
        return None
    return int(np.count_nonzero((a == b) & active)) / count


def similarity(a: Signature, b: Signature) -> float:
    """0–1，1 表示一模一样。纯色画面按颜色比，其余按感知哈希比（整幅和上半部分取较像的）。"""
    full = _agreement(a.full, b.full)
    if full is None:  # 两幅都是纯色
        return max(0.0, 1.0 - float(np.linalg.norm(a.color - b.color)) / _FLAT_COLOR_RANGE)
    return max(full, _agreement(a.top, b.top) or 0.0)


def sample_times(plan: EditPlan) -> list[float]:
    """成片里要抽帧比对的时间点：每个镜头取前、中、后三处；镜头太多时每个只取中间。"""
    per_shot = (1 / 6, 1 / 2, 5 / 6) if len(plan.timeline) * 3 <= MAX_HASH_FRAMES else (1 / 2,)
    times, frame = [], 0
    for item in plan.timeline:
        frames = clip_frames(item)
        times += [(frame + frames * position) / OUT_FPS for position in per_shot]
        frame += frames
    return times[:MAX_HASH_FRAMES]


def read_frames(video: Path, times: list[float]) -> list[tuple[float, np.ndarray]]:
    capture = cv2.VideoCapture(str(video))
    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        result = []
        for t in times:
            number = min(max(0, round(t * OUT_FPS)), max(0, total - 1))
            capture.set(cv2.CAP_PROP_POS_FRAMES, number)
            ok, image = capture.read()
            if ok:
                result.append((t, image))
        return result
    finally:
        capture.release()


def frame_similarity_check(render: Path, plan: EditPlan, reference_frames: list[Path], threshold: float) -> Check:
    name = "画面与参考视频的相似度"
    references: list[tuple[str, Signature]] = []
    for path in reference_frames:
        image = cv2.imread(str(path))
        if image is None:
            continue
        references.append((path.name, signature(image)))
        references.append((f"{path.name}（镜像）", signature(cv2.flip(image, 1))))  # 左右翻转是常见的伪装手法
    if not references:
        return Check(id="frame_similarity", name=name, status=WARN, detail="找不到参考视频的关键帧，没法比对")

    frames = read_frames(render, sample_times(plan))
    if not frames:
        return Check(id="frame_similarity", name=name, status=WARN, detail="读不出成片的画面，没法比对")

    worst = (0.0, 0.0, "")
    over = 0
    for t, image in frames:
        mine = signature(image)
        best = max(((similarity(mine, ref), ref_name) for ref_name, ref in references), key=lambda pair: pair[0])
        if best[0] >= threshold:
            over += 1
        if best[0] > worst[0]:
            worst = (best[0], t, best[1])

    detail = f"最像的一处：成片第 {worst[1]:.1f} 秒与参考帧 {worst[2]}，相似度 {worst[0]:.2f}（阈值 {threshold:g}）"
    if over:
        detail += f"；抽查的 {len(frames)} 帧里有 {over} 帧达到阈值"
    return Check(id="frame_similarity", name=name, status=FAIL if over else PASS, detail=detail)


def copy_overlap_check(copy_doc: CopyDoc | None, threshold: float) -> Check:
    name = "文案与参考台词的重合度"
    if copy_doc is None or not copy_doc.full_text:
        return Check(id="copy_overlap", name=name, status=WARN, detail="这一版没有文案")
    detail = f"{copy_doc.overlap:.0%}（阈值 {threshold:.0%}）"
    if copy_doc.overlap_phrases:
        detail += "；撞上的短语：" + "、".join(repr(p) for p in copy_doc.overlap_phrases[:8])
    return Check(id="copy_overlap", name=name, status=PASS if copy_doc.overlap < threshold else FAIL, detail=detail)


# ── 规则项 ──


class RuleVerdict(BaseModel):
    id: str = Field(description="规则的 id，照抄")
    verdict: Literal["pass", "fail", "unsure"] = Field(
        description="pass 符合；fail 明确不符合；unsure 从截图和文案里判断不了，需要人来确认"
    )
    note: str = Field(description="一句中文说明依据；unsure 时写明需要人确认什么")


class RuleReview(BaseModel):
    verdicts: list[RuleVerdict] = Field(description="规则清单里的每条规则各一条结论")


RULES_SYSTEM = """你是带货短视频的合规质检员，帮一位在 TikTok Shop 美国站卖宠物用品的卖家在发布前检查成片。
你会拿到规则清单、成片的若干截图（按时间顺序）、每个镜头的来源说明和文案。请逐条规则给结论。

要求：
- 只依据给你的材料判断。截图和文案里看不出来的（例如是否与商品详情页一致），选 unsure 并写明需要人确认什么。
- 不要因为拿不准就判 pass。
- 说明用简体中文，一句话。"""


def _rules_prompt(
    rules: list[QCRule],
    plan: EditPlan,
    segments: dict[int, AssetSegment],
    copy_doc: CopyDoc | None,
    product_name: str,
    selling_points: list[str],
    differentiation: list[Check],
) -> str:
    lines = ["规则清单："]
    lines += [f"- {rule.id}：{rule.text}" for rule in rules]
    lines += ["", f"产品：{product_name}", "卖点：" + "；".join(p for p in selling_points if p), ""]
    lines.append(f"成片 {plan.duration:.1f} 秒，共 {len(plan.timeline)} 个镜头：")
    for item in plan.timeline:
        if item.origin == ORIGIN_AI:
            what = "AI 生成的辅助镜头（不含产品）"
        else:
            tags = (segments[item.segment_id].tags or {}) if item.segment_id in segments else {}
            what = "实拍素材：" + "，".join(
                p
                for p in (tags.get("who", ""), tags.get("action", ""), "产品出镜" if tags.get("product_visible") else "")
                if p
            )
        lines.append(f"镜头 {item.shot} · {item.duration:.1f} 秒 · {what}")
    ratio = ai_ratio(plan)
    lines.append(
        f"AI 镜头占成片时长的 {ratio:.0%}，发布时系统会打上 AI 生成内容的标注。" if ratio else "这条成片没有用 AI 生成的镜头。"
    )
    if copy_doc is not None:
        lines += ["", f"标题：{copy_doc.title!r}", "话题标签：" + " ".join(f"#{tag}" for tag in copy_doc.hashtags)]
        for line in copy_doc.lines:
            lines.append(f"镜头 {line.shot} 口播：{line.voiceover!r} 字幕：{line.subtitle!r}")
    lines += ["", "程序算出的差异化检查结果："]
    lines += [f"- {check.name}：{check.detail}" for check in differentiation]
    lines += ["", "上面的图是成片的截图，按时间顺序。请逐条规则给出结论。"]
    return "\n".join(lines)


def save_rule_frames(render: Path, duration: float, out_dir: Path) -> list[Path]:
    """从成片里均匀抽几张截图存下来，给模型看。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    times = [duration * (i + 0.5) / RULE_FRAMES for i in range(RULE_FRAMES)]
    paths = []
    for i, (_t, image) in enumerate(read_frames(render, times), start=1):
        small = cv2.resize(image, (540, 960), interpolation=cv2.INTER_AREA)
        path = out_dir / f"frame_{i:02d}.jpg"
        cv2.imwrite(str(path), small, [cv2.IMWRITE_JPEG_QUALITY, 85])
        paths.append(path)
    return paths


def rule_checks(
    llm: LLMClient,
    rules: list[QCRule],
    *,
    frames: list[Path],
    plan: EditPlan,
    segments: list[AssetSegment],
    copy_doc: CopyDoc | None,
    product_name: str,
    selling_points: list[str],
    differentiation: list[Check],
    model: str | None = None,
) -> list[Check]:
    by_id = {segment.id: segment for segment in segments}
    review = llm.complete_json(
        system=RULES_SYSTEM,
        prompt=_rules_prompt(rules, plan, by_id, copy_doc, product_name, selling_points, differentiation),
        schema=RuleReview,
        images=frames,
        model=model,
    )
    verdicts = {v.id: v for v in review.verdicts}
    checks = []
    for rule in rules:
        verdict = verdicts.get(rule.id)
        if verdict is None:
            checks.append(Check(id=rule.id, name=rule.text, status=WARN, detail="模型没有检查这一条，需要人工确认"))
        elif verdict.verdict == "unsure":
            checks.append(Check(id=rule.id, name=rule.text, status=WARN, detail=f"需要人工确认：{verdict.note}"))
        else:
            checks.append(Check(id=rule.id, name=rule.text, status=verdict.verdict, detail=verdict.note))
    return checks


# ── 汇总 ──


def run_qc(
    *,
    render: Path,
    plan: EditPlan,
    cues: list[Cue],
    voiceover_overrun: float,
    reference_frames: list[Path],
    copy_doc: CopyDoc | None,
    segments: list[AssetSegment],
    product_name: str,
    selling_points: list[str],
    rules: list[QCRule],
    settings: RemakeSettings,
    llm: LLMClient,
    frames_dir: Path,
) -> QCReport:
    technical = technical_checks(render, plan, cues, settings, voiceover_overrun)
    differentiation = [
        frame_similarity_check(render, plan, reference_frames, settings.frame_similarity_max),
        copy_overlap_check(copy_doc, settings.copy_overlap_max),
    ]
    rules_result = rule_checks(
        llm,
        rules,
        frames=save_rule_frames(render, plan.duration, frames_dir),
        plan=plan,
        segments=segments,
        copy_doc=copy_doc,
        product_name=product_name,
        selling_points=selling_points,
        differentiation=differentiation,
    )
    everything = [*technical, *differentiation, *rules_result]
    return QCReport(
        passed=not any(check.status == FAIL for check in everything),
        blocking=any(check.status == FAIL for check in differentiation),
        technical=technical,
        differentiation=differentiation,
        rules=rules_result,
        ai_used=bool(plan.ai_shots),
        ai_shots=plan.ai_shots,
        ai_ratio=round(ai_ratio(plan), 4),
    )
