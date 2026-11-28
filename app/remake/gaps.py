"""缺口的把关和 AI 辅助镜头。

出片前先算两个占比，任何一个超限就不生成、不出片，先让使用者补拍：
- 缺口占比：没配到素材的镜头数 ÷ 总镜头数，上限 remake.gap_max_ratio。
- AI 占比：要由 AI 生成的镜头时长 ÷ 成片总时长，上限 remake.ai_max_ratio。

AI 只补“不出现产品”的缺口；产品出镜的缺口只进补拍清单。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from app.config import RemakeSettings
from app.gen import ShotGenerator
from app.storyboard.schema import StoryboardDoc

from .plan import PlanError
from .schema import FILL_AI, ORIGIN_AI, ORIGIN_FOOTAGE, EditPlan, Gap, TimelineItem

_EPS = 1e-9


def gap_ratio(plan: EditPlan, doc: StoryboardDoc) -> float:
    return len(plan.gaps) / doc.shot_count


def ai_ratio(plan: EditPlan) -> float:
    """AI 镜头占成片总时长的比例。生成之前和之后算出来是一样的。"""
    ai = sum(gap.duration for gap in plan.gaps if gap.fill == FILL_AI)
    footage = sum(item.duration for item in plan.timeline if item.origin == ORIGIN_FOOTAGE)
    return ai / (ai + footage) if ai + footage > 0 else 0.0


@dataclass
class Gate:
    ok: bool
    gap_ratio: float
    ai_ratio: float
    reasons: list[str] = field(default_factory=list)


def check_gates(plan: EditPlan, doc: StoryboardDoc, settings: RemakeSettings) -> Gate:
    gaps, ai = gap_ratio(plan, doc), ai_ratio(plan)
    reasons = []
    if not any(item.origin == ORIGIN_FOOTAGE for item in plan.timeline):
        reasons.append("没有一个镜头配到素材")
    if gaps > settings.gap_max_ratio + _EPS:
        reasons.append(
            f"{doc.shot_count} 个镜头里有 {len(plan.gaps)} 个没有合适的素材（{gaps:.0%}），"
            f"超过了 {settings.gap_max_ratio:.0%} 的上限"
        )
    if ai > settings.ai_max_ratio + _EPS:
        reasons.append(f"要靠 AI 生成的镜头占成片时长的 {ai:.0%}，超过了 {settings.ai_max_ratio:.0%} 的上限")
    return Gate(ok=not reasons, gap_ratio=gaps, ai_ratio=ai, reasons=reasons)


def gen_asset(gap: Gap) -> str:
    return f"gen/shot_{gap.shot:02d}.mp4"


def fill_ai_gaps(
    plan: EditPlan,
    doc: StoryboardDoc,
    settings: RemakeSettings,
    generator: ShotGenerator,
    directory: Path,
    progress: Callable[[int, int], None] = lambda done, total: None,
) -> EditPlan:
    """把标为可生成的缺口交给 gen/ 生成，作为 origin: ai 的镜头加进时间线。超限时直接拒绝。"""
    gate = check_gates(plan, doc, settings)
    if not gate.ok:
        raise PlanError("不能生成 AI 镜头：" + "；".join(gate.reasons))

    shots = {shot.index: shot for shot in doc.shots}
    todo = [gap for gap in plan.gaps if gap.fill == FILL_AI]
    items = [item for item in plan.timeline if item.origin == ORIGIN_FOOTAGE]
    for done, gap in enumerate(todo, start=1):
        if shots[gap.shot].product_visible:
            raise PlanError(f"镜头 {gap.shot} 有产品出镜，不能用 AI 生成")
        asset = gen_asset(gap)
        generator.generate(gap.prompt, gap.duration, directory / asset)
        items.append(
            TimelineItem(
                shot=gap.shot,
                origin=ORIGIN_AI,
                asset=asset,
                in_point=0.0,
                out_point=round(gap.duration, 3),
                reason="AI 生成的辅助镜头",
            )
        )
        progress(done, len(todo))
    return plan.model_copy(update={"timeline": sorted(items, key=lambda item: item.shot)})


def reshoot_markdown(plan: EditPlan, doc: StoryboardDoc, title: str) -> str:
    """补拍清单，发给拍摄的人。"""
    shots = {shot.index: shot for shot in doc.shots}
    lines = [f"# 补拍清单：{title}", ""]
    if not plan.reshoot:
        lines.append("没有需要补拍的镜头。")
    for gap in plan.reshoot:
        shot = shots[gap.shot]
        lines += [
            f"## 镜头 {gap.shot}（{shot.role}，{gap.duration:.1f} 秒）",
            "",
            f"- 要拍：{gap.need}",
            f"- 景别与运镜：{shot.shot_size}，{shot.camera or '不限'}",
            f"- 产品：{'要出镜' if shot.product_visible else '不出镜'}",
            f"- 时长：至少 {gap.duration:.1f} 秒，前后各多拍一两秒",
            "",
        ]
    return "\n".join(lines).rstrip() + "\n"
