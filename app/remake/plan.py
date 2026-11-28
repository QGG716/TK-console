"""规划：读分镜 JSON 和素材片段的标签，为每个镜头选一段素材，写成 edit_plan.json。

这一步不读参考视频文件，只读分镜 JSON。

分工：
- 模型看得懂“这个镜头要拍到什么”和“这段素材拍了什么”，由它提方案。
- 代码负责把关：入出点落在素材之内、同一段素材不重复用、产品出镜的镜头必须配产品出镜的素材、
  产品出镜的缺口只能补拍。模型给的方案不合规就改由规则来配。
- 模型没提到的镜头由规则配（只看产品是否出镜、时长够不够、画质），所以用假模型时也能出一版规划。
  规则不懂画面内容，也从不把缺口标成可以用 AI 生成。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.db.models import AssetSegment
from app.llm import LLMClient
from app.storyboard.schema import Shot, StoryboardDoc

from .schema import (
    FILL_AI,
    FILL_RESHOOT,
    ORIGIN_AI,
    ORIGIN_FOOTAGE,
    SPEED_MAX,
    SPEED_MIN,
    Assignment,
    EditPlan,
    Gap,
    PlanProposal,
    TimelineItem,
)

RULE_SLOWEST = 0.75  # 规则配素材时最多放慢到多少；再慢画面会明显卡顿
_EPS = 0.02  # 秒，时间比较的容差
_QUALITY_RANK = {"好": 0, "一般": 1, "差": 2}

SYSTEM = """你是短视频剪辑的规划师，帮一位把中国宠物用品卖到美国的卖家，用他自己拍的实拍素材翻拍一条带货短视频。
翻拍只学参考视频的结构（每个镜头多长、起什么作用、要拍到什么），画面全部用卖家自己的素材。

你会拿到参考视频的分镜（每个镜头的时长、作用、要拍到什么）和素材片段清单（每段拍了什么），请为每个镜头选一段素材。

规则：
- 每个镜头给一条安排。素材内容要对得上这个镜头要拍到的东西；对不上就不要硬配，把 segment_id 填 null 算作缺口。
- 分镜里标了“产品出镜”的镜头，只能用标签里产品出镜的素材。
- 同一段素材不要重复用在两个镜头里。画质标为“差”的素材不要用。
- 入点落在该片段所在的连续镜头之内，并且从入点起要有“镜头时长 × 变速”这么长的素材可用。
- 缺口要写清楚补拍什么。只有不出现产品的空镜、转场、氛围画面才可以填 AI 生成的提示词；
  有人、有宠物动作、或有产品的镜头只能补拍。"""


class PlanError(Exception):
    """规划不合规。消息面向使用者。"""


@dataclass
class _Used:
    """记录每个素材文件里已经用掉的时间段，避免重复使用。"""

    spans: dict[str, list[tuple[float, float]]] = field(default_factory=dict)

    def free_windows(self, path: str, start: float, end: float) -> list[tuple[float, float]]:
        windows, cursor = [], start
        for a, b in sorted(self.spans.get(path, [])):
            if b <= start or a >= end:
                continue
            if a > cursor:
                windows.append((cursor, a))
            cursor = max(cursor, b)
        if cursor < end:
            windows.append((cursor, end))
        return windows

    def take(self, path: str, start: float, end: float) -> None:
        self.spans.setdefault(path, []).append((start, end))


def _take_bounds(segment: AssetSegment) -> tuple[float, float]:
    tags = segment.tags or {}
    return float(tags.get("take_start", segment.start)), float(tags.get("take_end", segment.end))


def _place(
    segment: AssetSegment, need: float, prefer: float, used: _Used
) -> tuple[float, float] | None:
    """在片段所在的连续镜头里找一段 need 秒长、还没用过的素材，尽量靠近 prefer。"""
    take_start, take_end = _take_bounds(segment)
    best: tuple[float, float] | None = None
    for a, b in used.free_windows(segment.path, take_start, take_end):
        if b - a < need - _EPS:
            continue
        start = min(max(prefer, a), max(a, b - need))
        if best is None or abs(start - prefer) < abs(best[0] - prefer):
            best = (start, min(start + need, b))
    return best


def _longest_free(segment: AssetSegment, used: _Used) -> float:
    take_start, take_end = _take_bounds(segment)
    return max((b - a for a, b in used.free_windows(segment.path, take_start, take_end)), default=0.0)


def _product_ok(shot: Shot, segment: AssetSegment) -> bool:
    return not shot.product_visible or bool((segment.tags or {}).get("product_visible"))


def _usable(segment: AssetSegment) -> bool:
    return (segment.tags or {}).get("quality") != "差"


def _item(shot: Shot, segment: AssetSegment, start: float, speed: float, **extra) -> TimelineItem:
    return TimelineItem(
        shot=shot.index,
        origin=ORIGIN_FOOTAGE,
        asset=segment.path,
        in_point=round(start, 3),
        out_point=round(start + shot.duration * speed, 3),
        speed=round(speed, 3),
        segment_id=segment.id,
        **extra,
    )


def _from_model(
    shot: Shot, assignment: Assignment, segments: dict[int, AssetSegment], used: _Used
) -> TimelineItem | None:
    """按模型的安排落位；不合规（素材不存在、产品对不上、放不下）返回 None，交给规则处理。"""
    segment = segments.get(assignment.segment_id)
    if segment is None or not _usable(segment) or not _product_ok(shot, segment):
        return None
    speed = min(max(assignment.speed or 1.0, SPEED_MIN), SPEED_MAX)
    prefer = assignment.in_point if assignment.in_point is not None else segment.start
    window = _place(segment, shot.duration * speed, prefer, used)
    if window is None:
        # 素材不够长：放慢到刚好铺满，仍不够就放弃
        speed = _longest_free(segment, used) / shot.duration
        if speed < SPEED_MIN:
            return None
        speed = min(speed, SPEED_MAX)
        window = _place(segment, shot.duration * speed, prefer, used)
        if window is None:
            return None
    used.take(segment.path, window[0], window[0] + shot.duration * speed)
    return _item(shot, segment, window[0], speed, crop=assignment.crop, matched_by="model", reason=assignment.reason)


def _from_rules(shot: Shot, segments: list[AssetSegment], used: _Used) -> TimelineItem | None:
    """规则配素材：产品是否出镜要对得上，时长要够（最多放慢到 RULE_SLOWEST），再按画质和景别挑。"""
    best: tuple[tuple, AssetSegment, float, float] | None = None
    for segment in segments:
        if not _usable(segment) or not _product_ok(shot, segment):
            continue
        tags = segment.tags or {}
        speed = 1.0
        window = _place(segment, shot.duration, segment.start, used)
        if window is None:
            speed = _longest_free(segment, used) / shot.duration
            if speed < RULE_SLOWEST:
                continue
            speed = min(speed, 1.0)
            window = _place(segment, shot.duration * speed, segment.start, used)
            if window is None:
                continue
        score = (
            bool(tags.get("product_visible")) != shot.product_visible,  # 产品出镜与否和分镜一致的优先
            _QUALITY_RANK.get(tags.get("quality"), 1),
            speed != 1.0,
            tags.get("shot_size") != shot.shot_size,
            abs(window[0] - segment.start) > _EPS,  # 能从片段开头用起的优先
            round(_longest_free(segment, used) - shot.duration * speed, 2),  # 长素材留给长镜头
            segment.id,
        )
        if best is None or score < best[0]:
            best = (score, segment, window[0], speed)
    if best is None:
        return None
    _score, segment, start, speed = best
    used.take(segment.path, start, start + shot.duration * speed)
    return _item(shot, segment, start, speed, matched_by="rule", reason="按产品是否出镜、时长和画质自动配的")


def _default_need(shot: Shot) -> str:
    what = shot.remake_note or shot.subject_action or "按分镜这个镜头的内容"
    parts = [shot.shot_size, shot.camera, f"{shot.duration:.1f} 秒", "产品要出镜" if shot.product_visible else ""]
    return "，".join(p for p in parts if p) + f"：{what}"


def _gap(shot: Shot, assignment: Assignment | None, product_name: str) -> Gap:
    need = (assignment.gap_need.strip() if assignment else "") or _default_need(shot)
    prompt = assignment.gap_ai_prompt.strip() if assignment else ""
    # 产品出镜的缺口只能补拍；提示词里提到产品的也不生成
    mentions_product = bool(product_name.strip()) and product_name.strip().lower() in prompt.lower()
    can_generate = bool(prompt) and not shot.product_visible and not mentions_product
    return Gap(
        shot=shot.index,
        need=need,
        fill=FILL_AI if can_generate else FILL_RESHOOT,
        duration=shot.duration,
        prompt=prompt if can_generate else "",
    )


def _prompt(
    doc: StoryboardDoc,
    segments: list[AssetSegment],
    product_name: str,
    selling_points: list[str],
    feedback: str,
    previous: EditPlan | None,
) -> str:
    lines = [f"产品：{product_name}", "卖点：" + "；".join(p for p in selling_points if p), ""]
    lines.append(f"参考视频的分镜（共 {doc.shot_count} 个镜头，{doc.duration:.1f} 秒，钩子类型：{doc.structure.hook_type}）：")
    for shot in doc.shots:
        parts = [
            f"镜头 {shot.index}",
            f"{shot.duration:.2f} 秒",
            f"[{shot.role}]",
            shot.shot_size,
            shot.camera,
            "产品出镜" if shot.product_visible else "产品不出镜",
            f"原片内容：{shot.subject_action}" if shot.subject_action else "",
            f"翻拍要点：{shot.remake_note}" if shot.remake_note else "",
        ]
        lines.append(" · ".join(p for p in parts if p))

    lines += ["", f"素材片段（共 {len(segments)} 段）："]
    for segment in segments:
        tags = segment.tags or {}
        take_start, take_end = _take_bounds(segment)
        parts = [
            f"片段 {segment.id}",
            f"{segment.path} {segment.start:.2f}–{segment.end:.2f} 秒",
            f"所在连续镜头 {take_start:.2f}–{take_end:.2f} 秒",
            tags.get("shot_size", ""),
            tags.get("who", ""),
            tags.get("action", ""),
            "产品出镜" if tags.get("product_visible") else "产品不出镜",
            f"画质{tags.get('quality', '一般')}" + (f"（{tags['quality_note']}）" if tags.get("quality_note") else ""),
            f"画面 {tags.get('width')}×{tags.get('height')}" if tags.get("width") else "",
        ]
        lines.append(" · ".join(p for p in parts if p))

    if feedback:
        lines += ["", f"上一版成片被打回了，卖家的意见：{feedback!r}", "请按这个意见调整。"]
        if previous is not None and previous.timeline:
            lines.append("上一版的安排：")
            for item in previous.timeline:
                lines.append(f"镜头 {item.shot} → {item.asset} {item.in_point:.2f}–{item.out_point:.2f} 秒（{item.origin}）")
    lines += ["", "请为每个镜头给出安排。"]
    return "\n".join(lines)


def make_plan(
    *,
    doc: StoryboardDoc,
    storyboard_ref: str,
    project_code: str,
    product_name: str,
    selling_points: list[str],
    segments: list[AssetSegment],
    llm: LLMClient,
    feedback: str = "",
    previous: EditPlan | None = None,
    model: str | None = None,
) -> EditPlan:
    """出一版规划：每个镜头要么进时间线，要么进缺口。返回前已校验。"""
    proposal = llm.complete_json(
        system=SYSTEM,
        prompt=_prompt(doc, segments, product_name, selling_points, feedback, previous),
        schema=PlanProposal,
        model=model,
    )
    by_shot: dict[int, Assignment] = {}
    for assignment in proposal.assignments:
        by_shot.setdefault(assignment.shot, assignment)

    by_id = {segment.id: segment for segment in segments}
    used = _Used()
    placed: dict[int, TimelineItem] = {}
    gaps: dict[int, Gap] = {}
    leftover: list[Shot] = []

    for shot in doc.shots:
        assignment = by_shot.get(shot.index)
        if assignment is None:
            leftover.append(shot)
        elif assignment.segment_id is None:
            gaps[shot.index] = _gap(shot, assignment, product_name)  # 模型认定是缺口，规则不去硬配
        else:
            item = _from_model(shot, assignment, by_id, used)
            if item is not None:
                placed[shot.index] = item
            else:
                leftover.append(shot)

    # 难配的先配：要产品出镜的、时长长的
    for shot in sorted(leftover, key=lambda s: (not s.product_visible, -s.duration, s.index)):
        item = _from_rules(shot, segments, used)
        if item is not None:
            placed[shot.index] = item
        else:
            gaps[shot.index] = _gap(shot, by_shot.get(shot.index), product_name)

    plan = EditPlan(
        project_id=project_code,
        storyboard=storyboard_ref,
        timeline=[placed[i] for i in sorted(placed)],
        gaps=[gaps[i] for i in sorted(gaps)],
        feedback=feedback,
    )
    validate_plan(plan, doc, segments)
    return plan


def validate_plan(plan: EditPlan, doc: StoryboardDoc, segments: list[AssetSegment]) -> None:
    """edit_plan.json 的规矩，不合规抛 PlanError。"""
    shots = {shot.index: shot for shot in doc.shots}
    by_id = {segment.id: segment for segment in segments}
    footage = [item for item in plan.timeline if item.origin == ORIGIN_FOOTAGE]
    generated = [item for item in plan.timeline if item.origin == ORIGIN_AI]
    gaps = {gap.shot: gap for gap in plan.gaps}

    if len(gaps) != len(plan.gaps):
        raise PlanError("同一个镜头在缺口里出现了两次")
    covered = [item.shot for item in footage] + list(gaps)
    if sorted(covered) != sorted(shots):
        raise PlanError("每个镜头必须正好出现一次：要么配到素材，要么进缺口")
    if [item.shot for item in plan.timeline] != sorted(item.shot for item in plan.timeline):
        raise PlanError("时间线没有按镜头顺序排")

    for gap in plan.gaps:
        if gap.fill == FILL_AI and shots[gap.shot].product_visible:
            raise PlanError(f"镜头 {gap.shot} 有产品出镜，缺口只能补拍，不能用 AI 生成")

    for item in generated:
        gap = gaps.get(item.shot)
        if gap is None or gap.fill != FILL_AI:
            raise PlanError(f"镜头 {item.shot} 标成了 AI 镜头，但它不是可以生成的缺口")

    used = _Used()
    for item in footage:
        shot = shots[item.shot]
        segment = by_id.get(item.segment_id)
        if segment is None or segment.path != item.asset:
            raise PlanError(f"镜头 {item.shot} 引用的素材片段不存在")
        if not _product_ok(shot, segment):
            raise PlanError(f"镜头 {item.shot} 要产品出镜，但配的素材里没有产品")
        if not SPEED_MIN - 1e-6 <= item.speed <= SPEED_MAX + 1e-6:
            raise PlanError(f"镜头 {item.shot} 的变速 {item.speed} 超出 {SPEED_MIN}–{SPEED_MAX}")
        take_start, take_end = _take_bounds(segment)
        if item.in_point < take_start - _EPS or item.out_point > take_end + _EPS or item.out_point <= item.in_point:
            raise PlanError(f"镜头 {item.shot} 的入出点超出了素材的范围")
        if abs(item.duration - shot.duration) > max(0.1, 0.05 * shot.duration):
            raise PlanError(f"镜头 {item.shot} 剪出来的时长和分镜对不上")
        if any(item.in_point < b - _EPS and item.out_point > a + _EPS for a, b in used.spans.get(item.asset, [])):
            raise PlanError(f"镜头 {item.shot} 用的素材和别的镜头重复了")
        used.take(item.asset, item.in_point, item.out_point)
