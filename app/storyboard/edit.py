"""人工修改分镜：合并相邻镜头、拆分镜头、改字段。都是纯函数，返回新的 StoryboardDoc。"""

from __future__ import annotations

from .schema import Shot, StoryboardDoc

MIN_PIECE_SEC = 0.1  # 拆分后每一段至少这么长


class EditError(Exception):
    """改不了：序号不对、拆分点不在镜头里等。消息面向使用者。"""


def _rebuild(doc: StoryboardDoc, shots: list[Shot]) -> StoryboardDoc:
    renumbered = [shot.model_copy(update={"index": i}) for i, shot in enumerate(shots, start=1)]
    return StoryboardDoc(
        video_id=doc.video_id,
        duration=doc.duration,
        shot_count=len(renumbered),
        structure=doc.structure,
        shots=renumbered,
    )


def _join(a: str, b: str, separator: str) -> str:
    a, b = a.strip(), b.strip()
    if not b or a == b:
        return a
    if not a:
        return b
    return f"{a}{separator}{b}"


def _find(doc: StoryboardDoc, index: int) -> int:
    if not 1 <= index <= len(doc.shots):
        raise EditError(f"没有第 {index} 个镜头")
    return index - 1


def merge_with_next(doc: StoryboardDoc, index: int) -> StoryboardDoc:
    """把第 index 个镜头和它后面那个合成一个。景别、运镜、作用沿用前一个，文字内容拼接。"""
    i = _find(doc, index)
    if i == len(doc.shots) - 1:
        raise EditError("最后一个镜头后面没有可以合并的镜头")
    a, b = doc.shots[i], doc.shots[i + 1]
    merged = a.model_copy(
        update={
            "end": b.end,
            "duration": round(b.end - a.start, 3),
            "subject_action": _join(a.subject_action, b.subject_action, "；"),
            "on_screen_text": _join(a.on_screen_text, b.on_screen_text, " / "),
            "speech": _join(a.speech, b.speech, " "),
            "audio": _join(a.audio, b.audio, "；"),
            "product_visible": a.product_visible or b.product_visible,
            "remake_note": _join(a.remake_note, b.remake_note, "；"),
            "frames": [],  # 由调用方按新的起止时间重新抽帧
        }
    )
    return _rebuild(doc, [*doc.shots[:i], merged, *doc.shots[i + 2 :]])


def split_at(doc: StoryboardDoc, index: int, at: float) -> StoryboardDoc:
    """在第 at 秒（整条视频的时间）把第 index 个镜头拆成两个。两段先沿用原来的描述，再各自修改。"""
    i = _find(doc, index)
    shot = doc.shots[i]
    if not shot.start + MIN_PIECE_SEC <= at <= shot.end - MIN_PIECE_SEC:
        raise EditError(
            f"拆分点要在 {shot.start + MIN_PIECE_SEC:.2f} 到 {shot.end - MIN_PIECE_SEC:.2f} 秒之间"
            f"（镜头 {index} 是 {shot.start:.2f}–{shot.end:.2f} 秒）"
        )
    at = round(at, 3)
    first = shot.model_copy(update={"end": at, "duration": round(at - shot.start, 3), "frames": []})
    second = shot.model_copy(update={"start": at, "duration": round(shot.end - at, 3), "frames": []})
    return _rebuild(doc, [*doc.shots[:i], first, second, *doc.shots[i + 1 :]])


EDITABLE_FIELDS = (
    "shot_size",
    "camera",
    "subject_action",
    "on_screen_text",
    "speech",
    "audio",
    "role",
    "product_visible",
    "remake_note",
)


def update_fields(doc: StoryboardDoc, changes: dict[int, dict], structure: dict | None = None) -> StoryboardDoc:
    """changes: {镜头序号: {字段: 新值}}；structure: 整体结构里要改的字段。取值不合法时抛 EditError。"""
    shots = []
    for shot in doc.shots:
        patch = {k: v for k, v in changes.get(shot.index, {}).items() if k in EDITABLE_FIELDS}
        shots.append(shot.model_copy(update=patch) if patch else shot)
    new_structure = doc.structure.model_copy(update=structure) if structure else doc.structure
    try:
        # model_copy 不做校验，这里整体重新校验一遍（景别、作用的取值等）
        return StoryboardDoc.model_validate(
            {
                "video_id": doc.video_id,
                "duration": doc.duration,
                "shot_count": len(shots),
                "structure": new_structure.model_dump(),
                "shots": [s.model_dump() for s in shots],
            }
        )
    except ValueError as exc:
        raise EditError(f"有字段的取值不对：{exc}") from exc
