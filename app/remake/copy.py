"""文案：按分镜结构重写英文口播、字幕、标题、话题标签，并算出与参考视频台词的重合度。

写文案时不把参考视频的台词和画面文字发给模型，只给结构（每个镜头的作用、时长）和我方画面的内容，
让它从产品和卖点出发重新写。重合度由代码事后计算：新文案里的三词短语有多大比例出现在参考文本里。
重合度达到上限时，把撞上的短语告诉模型，重写一次。
"""

from __future__ import annotations

import re

from app.db.models import AssetSegment
from app.llm import LLMClient
from app.storyboard.schema import StoryboardDoc

from .schema import ORIGIN_AI, CopyDoc, CopyDraft, CopyLine, EditPlan

NGRAM = 3

SYSTEM = """You write short-form video copy for a seller of pet products on TikTok Shop US.
The viewers are American pet owners. Write natural, casual, spoken American English, the way a real pet owner talks to camera.

Rules:
- Write original lines from the product and its selling points. You are given only the structure of a reference video
  (what each shot is for and how long it is), never its wording.
- Only claim what the selling points say. No medical claims, no invented discounts, prices, numbers or guarantees.
- Voiceover must fit the shot: about 2.5 words per second.
- Subtitles are burned on screen: at most 10 words each, no emoji, no hashtags.
- The hook (first shots) should stop the scroll; the last shot should tell viewers what to do next."""


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def reference_text(doc: StoryboardDoc) -> str:
    """参考视频里说过的和写在画面上的全部文字。"""
    return "\n".join(part for shot in doc.shots for part in (shot.speech, shot.on_screen_text) if part)


def overlap(pieces: list[str], reference: str, n: int = NGRAM) -> tuple[float, list[str]]:
    """新文案的 n 词短语有多大比例出现在参考文本里，以及撞上的是哪些短语。

    pieces 是新文案的各个句子，短语不跨句子取。参考文本或句子不足 n 个词时按较短的长度比。
    """
    ref = _tokens(reference)
    if not ref:
        return 0.0, []
    total, hits = 0, []
    ref_grams: dict[int, set[tuple[str, ...]]] = {}
    for piece in pieces:
        words = _tokens(piece)
        size = min(n, len(words), len(ref))
        if size == 0:
            continue
        if size not in ref_grams:
            ref_grams[size] = {tuple(ref[i : i + size]) for i in range(len(ref) - size + 1)}
        grams = [tuple(words[i : i + size]) for i in range(len(words) - size + 1)]
        total += len(grams)
        hits += [" ".join(g) for g in grams if g in ref_grams[size]]
    if total == 0:
        return 0.0, []
    return len(hits) / total, list(dict.fromkeys(hits))


def copy_overlap(doc: CopyDoc, reference: str) -> tuple[float, list[str]]:
    pieces = [doc.title, *[line.voiceover for line in doc.lines], *[line.subtitle for line in doc.lines]]
    return overlap([p for p in pieces if p], reference)


def _prompt(
    doc: StoryboardDoc,
    plan: EditPlan,
    segments: dict[int, AssetSegment],
    product_name: str,
    selling_points: list[str],
    has_voiceover: bool,
    feedback: str,
    avoid: list[str],
) -> str:
    items = {item.shot: item for item in plan.timeline}
    lines = [
        f"Product: {product_name}",
        "Selling points: " + "; ".join(p for p in selling_points if p),
        "",
        f"Structure to follow ({doc.shot_count} shots, {doc.duration:.1f}s, hook type: {doc.structure.hook_type}):",
    ]
    for shot in doc.shots:
        item = items.get(shot.index)
        if item is None:
            ours = "not in this cut (to be reshot) — still write a line for it"
        elif item.origin == ORIGIN_AI:
            ours = "ambient b-roll without the product"
        else:
            tags = (segments[item.segment_id].tags or {}) if item.segment_id in segments else {}
            ours = "; ".join(p for p in (tags.get("who", ""), tags.get("action", "")) if p) or "our own footage"
        lines.append(
            f"Shot {shot.index} · {shot.duration:.1f}s · role: {shot.role} · "
            f"product {'visible' if shot.product_visible else 'not visible'} · our footage shows: {ours}"
        )
    lines.append("")
    lines.append(
        "A voiceover will be recorded from your script."
        if has_voiceover
        else "There may be no voiceover recording, so the subtitles must carry the message on their own."
    )
    if feedback:
        lines.append(f"The seller rejected the previous version with this note (it may be in Chinese): {feedback!r}")
    if avoid:
        lines.append("Do not use these phrases, rephrase them completely: " + "; ".join(repr(p) for p in avoid[:30]))
    lines.append("Write one line per shot, plus the title and hashtags.")
    return "\n".join(lines)


def _clean(draft: CopyDraft, doc: StoryboardDoc, storyboard_ref: str) -> CopyDoc:
    by_shot: dict[int, CopyLine] = {}
    for line in draft.lines:
        if 1 <= line.shot <= doc.shot_count:
            by_shot.setdefault(
                line.shot,
                CopyLine(shot=line.shot, voiceover=line.voiceover.strip(), subtitle=line.subtitle.strip()),
            )
    hashtags = [tag.strip().lstrip("#").replace(" ", "") for tag in draft.hashtags]
    return CopyDoc(
        storyboard=storyboard_ref,
        title=draft.title.strip(),
        hashtags=list(dict.fromkeys(tag for tag in hashtags if tag)),
        lines=[by_shot[i] for i in sorted(by_shot)],
    )


def write_copy(
    llm: LLMClient,
    *,
    doc: StoryboardDoc,
    plan: EditPlan,
    segments: list[AssetSegment],
    product_name: str,
    selling_points: list[str],
    max_overlap: float,
    has_voiceover: bool = False,
    feedback: str = "",
    model: str | None = None,
) -> CopyDoc:
    """写一套文案。重合度达到上限时带着撞上的短语重写一次，返回重合度较低的那一版。"""
    by_id = {segment.id: segment for segment in segments}
    reference = reference_text(doc)

    def attempt(avoid: list[str]) -> CopyDoc:
        draft = llm.complete_json(
            system=SYSTEM,
            prompt=_prompt(doc, plan, by_id, product_name, selling_points, has_voiceover, feedback, avoid),
            schema=CopyDraft,
            model=model,
        )
        copy_doc = _clean(draft, doc, plan.storyboard)
        ratio, phrases = copy_overlap(copy_doc, reference)
        return copy_doc.model_copy(update={"overlap": round(ratio, 4), "overlap_phrases": phrases})

    best = attempt([])
    if best.overlap >= max_overlap:
        second = attempt(best.overlap_phrases)
        if second.overlap < best.overlap:
            best = second
    return best


def apply_copy(plan: EditPlan, copy_doc: CopyDoc | None, voiceover: str | None) -> EditPlan:
    """把字幕和口播稿写进时间线的每个镜头，把录音文件写进 audio。"""
    timeline = []
    for item in plan.timeline:
        line = copy_doc.line_for(item.shot) if copy_doc else None
        timeline.append(
            item.model_copy(
                update={"text": line.subtitle if line else "", "voiceover": (line.voiceover or None) if line else None}
            )
        )
    return plan.model_copy(
        update={"timeline": timeline, "audio": plan.audio.model_copy(update={"voiceover": voiceover, "music": None})}
    )
