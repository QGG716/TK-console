"""M1：合并、拆分、改字段、导出 Markdown。"""

from __future__ import annotations

import pytest

from app.storyboard import edit
from app.storyboard.export import to_markdown
from app.storyboard.schema import StoryboardDoc


def make_doc() -> StoryboardDoc:
    def shot(index, start, end, **fields):
        base = {
            "index": index, "start": start, "end": end, "duration": round(end - start, 3),
            "shot_size": "中景", "camera": "固定", "role": "demo", "frames": [f"f_{index}.jpg"] * 3,
        }  # fmt: skip
        return {**base, **fields}

    return StoryboardDoc.model_validate(
        {
            "video_id": "v_0001",
            "duration": 9.0,
            "shot_count": 3,
            "structure": {"hook_type": "反差开场", "segments": ["hook", "demo", "cta"], "pacing": "快", "summary": "摘要"},
            "shots": [
                shot(1, 0.0, 2.0, shot_size="特写", role="hook", subject_action="猫推水碗", on_screen_text="oh no", speech="look at this"),
                shot(2, 2.0, 6.0, subject_action="猫用饮水机", speech="she loves it", product_visible=True, remake_note="拍出水口"),
                shot(3, 6.0, 9.0, role="cta", subject_action="主人指向链接", on_screen_text="link in bio"),
            ],
        }
    )


def test_merge_with_next():
    doc = edit.merge_with_next(make_doc(), 1)

    assert doc.shot_count == 2 and [s.index for s in doc.shots] == [1, 2]
    merged = doc.shots[0]
    assert (merged.start, merged.end, merged.duration) == (0.0, 6.0, 6.0)
    assert (merged.shot_size, merged.role) == ("特写", "hook")  # 沿用前一个
    assert merged.subject_action == "猫推水碗；猫用饮水机"
    assert merged.speech == "look at this she loves it"
    assert merged.on_screen_text == "oh no"
    assert merged.product_visible is True  # 任一出镜即出镜
    assert merged.frames == []  # 等待按新时间重新抽帧
    assert doc.shots[1].subject_action == "主人指向链接" and doc.shots[1].frames  # 后面的镜头不受影响
    assert doc.duration == 9.0


def test_merge_does_not_repeat_identical_text():
    doc = make_doc()
    doc = edit.update_fields(doc, {2: {"camera": "固定", "audio": "原声"}, 1: {"audio": "原声"}})
    assert edit.merge_with_next(doc, 1).shots[0].audio == "原声"


def test_merge_last_shot_is_refused():
    with pytest.raises(edit.EditError, match="最后一个"):
        edit.merge_with_next(make_doc(), 3)
    with pytest.raises(edit.EditError, match="没有第 7 个"):
        edit.merge_with_next(make_doc(), 7)


def test_split_at():
    doc = edit.split_at(make_doc(), 2, 3.5)

    assert doc.shot_count == 4 and [s.index for s in doc.shots] == [1, 2, 3, 4]
    first, second = doc.shots[1], doc.shots[2]
    assert (first.start, first.end, first.duration) == (2.0, 3.5, 1.5)
    assert (second.start, second.end, second.duration) == (3.5, 6.0, 2.5)
    assert first.subject_action == second.subject_action == "猫用饮水机"  # 两段先沿用原描述
    assert first.frames == [] and second.frames == []
    assert doc.shots[3].role == "cta"


@pytest.mark.parametrize("at", [2.0, 2.05, 5.98, 6.0, 1.0, 7.5])
def test_split_point_must_be_inside_the_shot(at):
    with pytest.raises(edit.EditError, match="拆分点"):
        edit.split_at(make_doc(), 2, at)


def test_merge_then_split_round_trip_keeps_timeline_valid():
    doc = make_doc()
    doc = edit.merge_with_next(doc, 2)
    doc = edit.split_at(doc, 1, 1.0)
    doc = edit.split_at(doc, 3, 7.25)
    assert [(s.start, s.end) for s in doc.shots] == [(0.0, 1.0), (1.0, 2.0), (2.0, 7.25), (7.25, 9.0)]
    StoryboardDoc.model_validate(doc.model_dump())  # 仍然首尾相接、铺满全片


def test_update_fields_and_structure():
    doc = edit.update_fields(
        make_doc(),
        {2: {"shot_size": "全景", "role": "proof", "remake_note": "多拍几个角度", "product_visible": False, "start": 0.0}},
        {"hook_type": "痛点提问"},
    )
    shot = doc.shots[1]
    assert (shot.shot_size, shot.role, shot.remake_note, shot.product_visible) == ("全景", "proof", "多拍几个角度", False)
    assert shot.start == 2.0  # 时间不能通过改字段来动
    assert doc.structure.hook_type == "痛点提问" and doc.structure.pacing == "快"
    assert doc.shots[0].subject_action == "猫推水碗"


def test_update_fields_rejects_invalid_choices():
    with pytest.raises(edit.EditError):
        edit.update_fields(make_doc(), {1: {"shot_size": "大特写"}})
    with pytest.raises(edit.EditError):
        edit.update_fields(make_doc(), {1: {"role": "intro"}})


def test_markdown_export():
    doc = edit.update_fields(make_doc(), {3: {"on_screen_text": "50% off | today"}})
    markdown = to_markdown(doc, title="猫咪饮水机")

    assert markdown.startswith("# 分镜脚本：猫咪饮水机\n")
    assert "- 镜头数：3" in markdown and "- 总时长：9.0 秒" in markdown and "- 平均镜头时长：3.0 秒" in markdown
    assert "- 钩子类型：反差开场" in markdown and "- 段落：hook → demo → cta" in markdown

    rows = [line for line in markdown.splitlines() if line.startswith("| ")]
    assert len(rows) == 2 + 3  # 表头、分隔线、三个镜头
    assert rows[0].count("|") == rows[2].count("|") == 13
    assert "| 1 | 0.0–2.0s | 2.0s | 特写 | 固定 | 猫推水碗 | oh no | look at this |" in rows[2]
    assert "| 是 | 拍出水口 |" in rows[3]
    assert "50% off \\| today" in rows[4]  # 竖线被转义，不会把表格撑坏
    assert rows[4].replace("\\|", "").count("|") == 13
