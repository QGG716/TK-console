"""M2 里不需要视频文件的部分：规划的规矩、缺口把关、文案重合度、字幕排版、裁切、画面相似度、补列。"""

from __future__ import annotations

import numpy as np
import pytest
from sqlalchemy import inspect, text

from app.db import init_db, make_engine
from app.db.models import AssetSegment
from app.gen.fake import FakeGenerator
from app.llm.fake import FakeLLM, placeholder_data
from app.remake import copy as copywriting
from app.remake import gaps, plan, qc, render
from app.remake.ingest import split_take
from app.remake.schema import CopyDoc, CopyLine, EditPlan, Gap, PlanProposal, TimelineItem
from app.storyboard.schema import Shot, StoryboardDoc, Structure


def make_doc(shots: list[tuple[float, bool]]) -> StoryboardDoc:
    """shots: [(时长, 产品是否出镜), ...]"""
    built, t = [], 0.0
    for i, (seconds, product) in enumerate(shots, start=1):
        built.append(
            Shot(index=i, start=t, end=t + seconds, duration=seconds, shot_size="中景", role="demo", product_visible=product)
        )
        t += seconds
    return StoryboardDoc(video_id="v_0001", duration=t, shot_count=len(built), structure=Structure(), shots=built)


def seg(id_: int, path: str, start: float, end: float, *, product=False, quality="好", take=None) -> AssetSegment:
    take = take or (start, end)
    tags = {"product_visible": product, "quality": quality, "shot_size": "中景", "take_start": take[0], "take_end": take[1]}
    return AssetSegment(id=id_, project_id=1, path=f"assets/{path}", start=start, end=end, tags=tags)


def run_plan(doc, segments, assignments=None, product_name="Cat Fountain"):
    def responder(call):
        assert call.schema is PlanProposal
        return {"assignments": assignments or []}

    return plan.make_plan(
        doc=doc,
        storyboard_ref="v_0001@1",
        project_code="p_0001",
        product_name=product_name,
        selling_points=["quiet", "easy to clean", "2L"],
        segments=segments,
        llm=FakeLLM(responder=responder),
    )


def assignment(shot, segment_id=None, **extra):
    base = {"shot": shot, "segment_id": segment_id, "in_point": None, "speed": 1.0, "crop": "9:16-center",
            "reason": "", "gap_need": "", "gap_ai_prompt": ""}  # fmt: skip
    return {**base, **extra}


# ── 规划 ──


def test_rules_match_product_shots_only_to_product_footage():
    doc = make_doc([(2.0, False), (2.0, True), (1.5, False)])
    segments = [seg(1, "a.mp4", 0, 4), seg(2, "b.mp4", 0, 4, product=True), seg(3, "c.mp4", 0, 3)]
    result = run_plan(doc, segments)

    assert [item.shot for item in result.timeline] == [1, 2, 3]
    assert result.gaps == []
    by_shot = {item.shot: item for item in result.timeline}
    assert by_shot[2].asset == "assets/b.mp4"
    assert {by_shot[1].asset, by_shot[3].asset} == {"assets/a.mp4", "assets/c.mp4"}
    assert all(item.matched_by == "rule" and item.origin == "footage" for item in result.timeline)
    assert all(abs(item.duration - doc.shots[item.shot - 1].duration) < 0.01 for item in result.timeline)


def test_product_shot_without_product_footage_becomes_a_reshoot_gap():
    doc = make_doc([(2.0, False), (2.0, True)])
    result = run_plan(doc, [seg(1, "a.mp4", 0, 6), seg(2, "b.mp4", 0, 6)])

    assert [item.shot for item in result.timeline] == [1]
    assert [(gap.shot, gap.fill) for gap in result.gaps] == [(2, "reshoot")]
    assert "产品要出镜" in result.gaps[0].need and "2.0 秒" in result.gaps[0].need


def test_same_footage_is_never_used_twice():
    doc = make_doc([(2.0, False), (2.0, False), (2.0, False)])
    result = run_plan(doc, [seg(1, "a.mp4", 0, 5)])  # 5 秒只够两个 2 秒的镜头

    assert len(result.timeline) == 2 and len(result.gaps) == 1
    first, second = result.timeline
    assert first.out_point <= second.in_point + 0.02 or second.out_point <= first.in_point + 0.02


def test_bad_quality_footage_is_not_used_and_short_footage_is_slowed_a_little():
    doc = make_doc([(2.0, False), (2.0, False)])
    result = run_plan(doc, [seg(1, "blurry.mp4", 0, 5, quality="差"), seg(2, "short.mp4", 0, 1.6)])

    assert [(item.shot, item.asset) for item in result.timeline] == [(1, "assets/short.mp4")]
    assert result.timeline[0].speed == pytest.approx(0.8)
    assert [gap.shot for gap in result.gaps] == [2]


def test_model_choices_are_followed_when_valid():
    doc = make_doc([(2.0, False), (1.0, False)])
    segments = [seg(1, "a.mp4", 0, 6), seg(2, "b.mp4", 0, 6)]
    result = run_plan(
        doc,
        segments,
        [
            assignment(1, 2, in_point=3.0, speed=1.5, crop="9:16-left", reason="猫正脸"),
            assignment(2, None, gap_need="窗外的空镜，1 秒", gap_ai_prompt="soft morning light through a window"),
        ],
    )

    item = result.timeline[0]
    assert (item.asset, item.in_point, item.out_point, item.speed, item.crop) == ("assets/b.mp4", 3.0, 6.0, 1.5, "9:16-left")
    assert (item.matched_by, item.reason) == ("model", "猫正脸")
    assert result.gaps == [
        Gap(shot=2, need="窗外的空镜，1 秒", fill="ai", duration=1.0, prompt="soft morning light through a window")
    ]


def test_model_cannot_put_non_product_footage_on_a_product_shot():
    doc = make_doc([(2.0, True)])
    segments = [seg(1, "nothing.mp4", 0, 6), seg(2, "product.mp4", 0, 6, product=True)]
    result = run_plan(doc, segments, [assignment(1, 1)])

    assert result.timeline[0].asset == "assets/product.mp4"  # 模型的选择不合规，改由规则配
    assert result.timeline[0].matched_by == "rule"


def test_product_gap_can_only_be_reshot_even_if_the_model_offers_a_prompt():
    doc = make_doc([(2.0, True), (2.0, False), (2.0, False)])
    result = run_plan(
        doc,
        [seg(1, "a.mp4", 0, 6)],
        [
            assignment(1, None, gap_ai_prompt="a sleek fountain on a kitchen counter"),
            assignment(2, None, gap_ai_prompt="a Cat Fountain glowing in the dark"),  # 提示词提到了产品
        ],
    )

    fills = {gap.shot: (gap.fill, gap.prompt) for gap in result.gaps}
    assert fills == {1: ("reshoot", ""), 2: ("reshoot", "")}


def test_in_point_is_moved_inside_the_take():
    doc = make_doc([(2.0, False)])
    segments = [seg(1, "a.mp4", 4, 8, take=(4, 8))]
    result = run_plan(doc, segments, [assignment(1, 1, in_point=7.5)])

    assert (result.timeline[0].in_point, result.timeline[0].out_point) == (6.0, 8.0)


def test_validate_plan_rejects_broken_plans():
    doc = make_doc([(2.0, True), (2.0, False)])
    segments = [seg(1, "a.mp4", 0, 6, product=True), seg(2, "b.mp4", 0, 6)]
    good = run_plan(doc, segments)
    plan.validate_plan(good, doc, segments)

    def broken(**update) -> EditPlan:
        return good.model_copy(update=update)

    footage = lambda shot, asset, segment_id, a, b: TimelineItem(  # noqa: E731
        shot=shot, origin="footage", asset=asset, in_point=a, out_point=b, segment_id=segment_id
    )
    cases = {
        "每个镜头必须正好出现一次": broken(timeline=good.timeline[:1]),
        "只能补拍": broken(
            timeline=good.timeline[1:], gaps=[Gap(shot=1, need="x", fill="ai", duration=2.0, prompt="x")]
        ),
        "没有产品": broken(timeline=[footage(1, "assets/b.mp4", 2, 0, 2), footage(2, "assets/b.mp4", 2, 3, 5)]),
        "重复": broken(timeline=[footage(1, "assets/a.mp4", 1, 0, 2), footage(2, "assets/a.mp4", 1, 1, 3)]),
        "超出了素材的范围": broken(timeline=[good.timeline[0], footage(2, "assets/b.mp4", 2, 5, 7)]),
        "时长和分镜对不上": broken(timeline=[good.timeline[0], footage(2, "assets/b.mp4", 2, 0, 1)]),
        "不是可以生成的缺口": broken(
            timeline=[
                good.timeline[0],
                good.timeline[1],
                TimelineItem(shot=2, origin="ai", asset="gen/shot_02.mp4", in_point=0, out_point=2),
            ]
        ),
    }
    for message, bad in cases.items():
        with pytest.raises(plan.PlanError, match=message):
            plan.validate_plan(bad, doc, segments)


def test_edit_plan_json_uses_the_spec_field_names():
    doc = make_doc([(2.0, False)])
    result = run_plan(doc, [seg(1, "a.mp4", 0, 6)])
    data = EditPlan.model_validate_json(result.dump_json()).model_dump(by_alias=True)

    assert data["project_id"] == "p_0001" and data["storyboard"] == "v_0001@1"
    assert {"shot", "origin", "asset", "in", "out", "speed", "crop", "text", "voiceover"} <= set(data["timeline"][0])
    assert data["audio"] == {"voiceover": None, "music": None}


# ── 缺口把关与 AI 镜头 ──


def test_gates_count_gaps_by_shots_and_ai_by_duration(config):
    settings = config.settings.remake
    doc = make_doc([(2.0, False)] * 8 + [(1.0, False)] * 2)  # 10 个镜头，18 秒
    segments = [seg(i, f"{i}.mp4", 0, 2.2) for i in range(1, 8)]  # 只有 7 段素材，每段只够一个镜头

    three_gaps = run_plan(doc, segments)
    gate = gaps.check_gates(three_gaps, doc, settings)
    assert gate.gap_ratio == pytest.approx(0.3) and gate.ok  # 正好三成，不算超

    four_gaps = run_plan(doc, segments[:6])
    gate = gaps.check_gates(four_gaps, doc, settings)
    assert not gate.ok and gate.gap_ratio == pytest.approx(0.4)
    assert "10 个镜头里有 4 个没有合适的素材" in gate.reasons[0]

    nothing = run_plan(doc, [])
    assert "没有一个镜头配到素材" in gaps.check_gates(nothing, doc, settings).reasons[0]


def test_ai_ratio_is_share_of_final_duration(config, tmp_path):
    settings = config.settings.remake
    doc = make_doc([(4.0, False), (4.0, False), (1.0, False), (1.0, False)])
    segments = [seg(1, "a.mp4", 0, 4.2), seg(2, "b.mp4", 0, 4.2)]
    ai = lambda shot: assignment(shot, None, gap_ai_prompt="clouds drifting")  # noqa: E731

    one = run_plan(doc, [*segments, seg(3, "c.mp4", 0, 2)], [ai(3)])
    assert gaps.ai_ratio(one) == pytest.approx(1 / 10)
    assert gaps.check_gates(one, doc, settings).ok

    # 一个镜头补拍、一个 AI：补拍的镜头不在成片里，分母只算成片时长
    mixed = run_plan(doc, segments, [ai(3)])
    assert gaps.ai_ratio(mixed) == pytest.approx(1 / 9)

    over = run_plan(make_doc([(4.0, False), (4.0, False), (1.5, False), (1.0, False)]), segments, [ai(3), ai(4)])
    over_doc = make_doc([(4.0, False), (4.0, False), (1.5, False), (1.0, False)])
    gate = gaps.check_gates(over, over_doc, settings)
    assert gaps.ai_ratio(over) == pytest.approx(2.5 / 10.5)
    assert not gate.ok and "AI" in gate.reasons[-1]

    generator = FakeGenerator()
    with pytest.raises(plan.PlanError, match="不能生成 AI 镜头"):
        gaps.fill_ai_gaps(over, over_doc, settings, generator, tmp_path)
    assert generator.prompts == [] and not (tmp_path / "gen").exists()


def test_fill_ai_gaps_adds_ai_items_in_order(config, tmp_path):
    doc = make_doc([(4.0, False), (1.0, False), (4.0, False), (2.0, False)])
    segments = [seg(1, "a.mp4", 0, 4.2), seg(2, "b.mp4", 0, 4.2), seg(3, "c.mp4", 0, 2.2)]
    draft = run_plan(doc, segments, [assignment(2, None, gap_ai_prompt="clouds drifting")])

    generator = FakeGenerator()
    filled = gaps.fill_ai_gaps(draft, doc, config.settings.remake, generator, tmp_path)

    assert [(item.shot, item.origin) for item in filled.timeline] == [
        (1, "footage"),
        (2, "ai"),
        (3, "footage"),
        (4, "footage"),
    ]
    assert filled.timeline[1].asset == "gen/shot_02.mp4" and (tmp_path / "gen/shot_02.mp4").is_file()
    assert generator.prompts == ["clouds drifting"] and filled.ai_shots == [2]
    plan.validate_plan(filled, doc, segments)
    assert gaps.ai_ratio(filled) == gaps.ai_ratio(draft)


def test_reshoot_markdown_lists_only_reshoot_gaps():
    doc = make_doc([(2.0, True), (1.0, False), (2.0, False)])
    result = run_plan(doc, [seg(1, "a.mp4", 0, 3)], [assignment(2, None, gap_ai_prompt="clouds")])
    markdown = gaps.reshoot_markdown(result, doc, "Cat Fountain（p_0001）")

    assert "# 补拍清单：Cat Fountain（p_0001）" in markdown
    assert "## 镜头 1" in markdown and "产品：要出镜" in markdown
    assert "## 镜头 2" not in markdown


# ── 文案 ──


def test_overlap_counts_shared_three_word_phrases():
    reference = "My cat hates every water bowl. So I tried this fountain."
    ratio, phrases = copywriting.overlap(["my cat hates every single bowl"], reference)
    assert ratio == pytest.approx(2 / 4) and phrases == ["my cat hates", "cat hates every"]

    assert copywriting.overlap(["Fresh water, zero mess."], reference) == (0.0, [])
    assert copywriting.overlap(["anything at all"], "") == (0.0, [])
    # 不足三个词时按较短的长度比；短语不跨句子取
    assert copywriting.overlap(["water bowl"], reference)[0] == 1.0
    assert copywriting.overlap(["my cat", "hates every"], reference)[0] == 1.0
    assert copywriting.overlap(["I tried", "this fountain today"], reference)[0] == pytest.approx(1 / 2)


def _copy_inputs():
    doc = make_doc([(2.0, False), (2.0, True)])
    shots = [
        doc.shots[0].model_copy(update={"speech": "my cat hates every water bowl", "on_screen_text": "POV: bowl #4"}),
        doc.shots[1].model_copy(update={"speech": "so I tried this fountain"}),
    ]
    doc = doc.model_copy(update={"shots": shots})
    segments = [seg(1, "a.mp4", 0, 5), seg(2, "b.mp4", 0, 5, product=True)]
    return doc, segments, run_plan(doc, segments)


def test_write_copy_never_sends_reference_wording_and_cleans_the_result():
    doc, segments, edit_plan = _copy_inputs()

    def responder(call):
        return {
            "lines": [
                {"shot": 1, "voiceover": " Does your cat ignore her bowl? ", "subtitle": "She ignores her bowl"},
                {"shot": 2, "voiceover": "This one keeps water moving.", "subtitle": ""},
                {"shot": 9, "voiceover": "no such shot", "subtitle": ""},
            ],
            "title": " Fresh water all day ",
            "hashtags": ["#catsoftiktok", "pet fountain", "catsoftiktok"],
        }

    llm = FakeLLM(responder=responder)
    result = copywriting.write_copy(
        llm, doc=doc, plan=edit_plan, segments=segments, product_name="Cat Fountain",
        selling_points=["quiet", "easy to clean", "2L"], max_overlap=0.3,
    )  # fmt: skip

    assert len(llm.calls) == 1
    prompt = llm.calls[0].prompt
    assert "hates every water bowl" not in prompt and "POV" not in prompt and "tried this fountain" not in prompt
    assert "Cat Fountain" in prompt and "role: demo" in prompt
    assert [line.shot for line in result.lines] == [1, 2]
    assert result.lines[0].voiceover == "Does your cat ignore her bowl?"
    assert (result.title, result.hashtags) == ("Fresh water all day", ["catsoftiktok", "petfountain"])
    assert result.overlap == 0.0 and result.storyboard == "v_0001@1"

    applied = copywriting.apply_copy(edit_plan, result, "vo/take1.wav")
    assert [(item.text, item.voiceover) for item in applied.timeline] == [
        ("She ignores her bowl", "Does your cat ignore her bowl?"),
        ("", "This one keeps water moving."),
    ]
    assert applied.audio.voiceover == "vo/take1.wav" and applied.audio.music is None


def test_write_copy_rewrites_once_when_it_overlaps_the_reference():
    doc, segments, edit_plan = _copy_inputs()
    answers = iter(["my cat hates every water bowl", "Does your cat walk past her bowl?"])

    def responder(call):
        return {"lines": [{"shot": 1, "voiceover": next(answers), "subtitle": ""}], "title": "", "hashtags": []}

    llm = FakeLLM(responder=responder)
    result = copywriting.write_copy(
        llm, doc=doc, plan=edit_plan, segments=segments, product_name="Cat Fountain",
        selling_points=["quiet"], max_overlap=0.3,
    )  # fmt: skip

    assert len(llm.calls) == 2
    assert "my cat hates" in llm.calls[1].prompt and "Do not use these phrases" in llm.calls[1].prompt
    assert result.lines[0].voiceover == "Does your cat walk past her bowl?" and result.overlap == 0.0


# ── 字幕排版、裁切、色调 ──


def test_split_take_cuts_long_takes_evenly():
    assert split_take((0.0, 5.0)) == [(0.0, 5.0)]
    assert split_take((2.0, 14.0)) == [(2.0, 8.0), (8.0, 14.0)]
    pieces = split_take((0.0, 13.0))
    assert len(pieces) == 3 and pieces[0][0] == 0.0 and pieces[-1][1] == 13.0
    assert all(b - a <= 6.0 for a, b in pieces)


def _timeline(*texts: str) -> EditPlan:
    items = [
        TimelineItem(shot=i, origin="footage", asset="assets/a.mp4", in_point=0, out_point=2.0, text=text)
        for i, text in enumerate(texts, start=1)
    ]
    return EditPlan(project_id="p_0001", storyboard="v_0001@1", timeline=items)


def test_subtitles_are_wrapped_inside_the_safe_area(config):
    margin = config.settings.remake.safe_margin
    box = 1080 - margin.left - margin.right
    cues = render.layout_subtitles(
        _timeline("POV: your cat rejects bowl number four and stares at you", "", "Short one"), margin
    )

    assert [(cue.shot, cue.start, cue.end) for cue in cues] == [(1, 0.0, 2.0), (3, 4.0, 6.0)]
    assert 1 < len(cues[0].lines) <= render.MAX_LINES and all(render.text_width(line) <= box for line in cues[0].lines)
    assert " ".join(cues[0].lines) == "POV: your cat rejects bowl number four and stares at you"
    assert all(cue.fits for cue in cues)


def test_subtitles_that_cannot_fit_are_flagged(config):
    margin = config.settings.remake.safe_margin
    too_many_lines = " ".join(["word"] * 60)
    one_huge_word = "Supercalifragilisticexpialidocious" * 2
    cues = render.layout_subtitles(_timeline(too_many_lines, one_huge_word), margin)

    assert [cue.fits for cue in cues] == [False, False]
    assert len(cues[0].lines) > render.MAX_LINES


def test_ass_file_has_margins_times_and_escaped_text(config, tmp_path):
    margin = config.settings.remake.safe_margin
    cues = render.layout_subtitles(_timeline("Use {this} one"), margin)
    render.write_ass(cues, margin, tmp_path / "subs.ass")
    content = (tmp_path / "subs.ass").read_text(encoding="utf-8")

    assert "PlayResX: 1080" in content and "PlayResY: 1920" in content
    assert f",2,{margin.left},{margin.right},{margin.bottom},1" in content
    assert "Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,Use (this) one" in content


@pytest.mark.parametrize(
    ("size", "crop", "expected"),
    [
        ((1080, 1920), "9:16-center", None),
        ((540, 960), "9:16-left", None),
        ((1920, 1080), "9:16-center", "crop=606:1080:657:0"),
        ((1920, 1080), "9:16-left", "crop=606:1080:0:0"),
        ((1920, 1080), "9:16-right", "crop=606:1080:1314:0"),
        ((1920, 1080), "9:16-top", "crop=606:1080:657:0"),
        ((1080, 2340), "9:16-center", "crop=1080:1920:0:210"),
        ((1080, 2340), "9:16-top", "crop=1080:1920:0:0"),
        ((1080, 2340), "9:16-bottom", "crop=1080:1920:0:420"),
    ],
)
def test_crop_filter(size, crop, expected):
    assert render.crop_filter(*size, crop) == expected


def test_grade_filters_pull_clips_toward_the_average_within_limits():
    assert render.grade_filters([(100.0, 60.0), (101.0, 61.0)], [2.0, 2.0]) == [None, None]
    assert render.grade_filters([(100.0, 60.0)], [2.0]) == [None]

    dark, bright, unknown = render.grade_filters([(60.0, 40.0), (180.0, 80.0), None], [2.0, 2.0, 2.0])
    assert dark == "eq=brightness=0.060:saturation=1.150"  # 差得再多也只修正到上限
    assert bright == "eq=brightness=-0.060:saturation=0.850"
    assert unknown is None


# ── 画面相似度 ──


def _textured(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    small = rng.integers(0, 255, size=(8, 5, 3), dtype=np.uint8)
    return np.kron(small, np.ones((40, 40, 1), dtype=np.uint8))  # 320×200 的大色块


def _flat(color: tuple[int, int, int]) -> np.ndarray:
    return np.full((320, 200, 3), color, dtype=np.uint8)


def test_similarity_of_identical_and_different_frames():
    a, b = qc.signature(_textured(1)), qc.signature(_textured(2))
    assert qc.similarity(a, a) == 1.0
    assert qc.similarity(a, b) < 0.8

    # 压暗一点、加一点噪点，还是同一幅画面
    noisy = np.clip(_textured(1).astype(int) * 0.9 + np.random.default_rng(0).integers(-6, 6, (320, 200, 3)), 0, 255)
    assert qc.similarity(a, qc.signature(noisy.astype(np.uint8))) > 0.9


def test_bottom_overlay_does_not_hide_a_copied_frame():
    original = _textured(3)
    with_subtitle = original.copy()
    with_subtitle[230:290, 20:180] = 255  # 下方盖一块字幕大小的白块
    assert qc.similarity(qc.signature(original), qc.signature(with_subtitle)) > 0.9


def test_flat_frames_compare_by_color():
    red, red2, blue = qc.signature(_flat((30, 30, 200))), qc.signature(_flat((34, 28, 196))), qc.signature(_flat((200, 40, 30)))
    assert red.flat and blue.flat
    assert qc.similarity(red, red2) > 0.85
    assert qc.similarity(red, blue) == 0.0
    assert qc.similarity(red, qc.signature(_textured(1))) == 0.0


def test_plain_frame_with_subtitles_is_not_mistaken_for_striped_footage():
    """回归：纯色画面烧了字幕，上半部分仍是纯色；它不该和彩条这类只有竖条的画面被判成相像。"""
    bars = np.zeros((320, 200, 3), dtype=np.uint8)
    for i, color in enumerate([(200, 200, 200), (0, 200, 200), (200, 200, 0), (0, 200, 0), (200, 0, 200)]):
        bars[:, i * 40 : (i + 1) * 40] = color
    plain = _flat((170, 60, 140))
    plain[230:290, 20:180] = 255
    for other in (bars, bars[:, ::-1].copy()):
        assert qc.similarity(qc.signature(plain), qc.signature(other)) < 0.5
    assert qc.similarity(qc.signature(bars), qc.signature(bars)) == 1.0
    assert qc.similarity(qc.signature(bars), qc.signature(bars[:, ::-1].copy())) < 0.8


# ── 表结构 ──


def test_new_nullable_columns_are_added_to_an_existing_database(config):
    from sqlmodel import Session

    from app.db import add_missing_columns
    from app.db.models import Project, Render, Storyboard, Video

    engine = make_engine(config.db_path)
    init_db(engine)
    with Session(engine) as session:
        video = Video(caption="x")
        session.add(video)
        session.commit()
        storyboard = Storyboard(video_id=video.id, json_path="x.json")
        session.add(storyboard)
        session.commit()
        project = Project(storyboard_id=storyboard.id, product_name="x")
        session.add(project)
        session.commit()
        session.add(Render(project_id=project.id, path="x.mp4"))
        session.commit()
    with engine.begin() as conn:  # 模拟 M1 时建的库：renders 表还没有 feedback 列
        conn.execute(text("ALTER TABLE renders DROP COLUMN feedback"))
    assert "feedback" not in {c["name"] for c in inspect(engine).get_columns("renders")}

    assert add_missing_columns(engine) == ["renders.feedback"]
    assert add_missing_columns(engine) == []
    with engine.begin() as conn:
        assert conn.execute(text("SELECT path, feedback FROM renders")).all() == [("x.mp4", None)]
    engine.dispose()


def test_fake_llm_placeholders_fit_the_remake_schemas():
    from app.remake.schema import CopyDraft, SegmentTags

    for schema in (SegmentTags, PlanProposal, CopyDraft, qc.RuleReview):
        schema.model_validate(placeholder_data(schema))
    assert CopyDoc(storyboard="v_0001@1", lines=[CopyLine(shot=1, voiceover="hi", subtitle="")]).full_text == "hi"
