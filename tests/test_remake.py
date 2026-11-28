"""M2 的端到端测试：合成素材从入库、规划一路跑到合成和质检，以及三种不该出片 / 不该通过的情况。

参考视频和素材都用 ffmpeg 现场合成。整个文件共用一份拆好的参考分镜（8 个镜头，第 4、6 个有产品出镜）。
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from app import jobs
from app.config import PROJECT_ROOT, AppConfig, load_config
from app.db import init_db, make_engine
from app.db.models import (
    JOB_DONE,
    PROJECT_NEEDS_RESHOOT,
    PROJECT_REVIEW,
    AssetSegment,
    Job,
    Project,
    Render,
    Storyboard,
    Video,
)
from app.gen.fake import FakeGenerator
from app.llm.fake import FakeLLM, placeholder_data
from app.remake import ingest, pipeline, render, store
from app.remake.plan import validate_plan
from app.remake.qc import QCReport
from app.storyboard import store as storyboard_store
from app.storyboard.importer import import_video
from app.storyboard.probe import probe
from app.worker import run_once
from tests.fixtures.make_video import make_test_video

# 参考视频：8 个镜头，共 14 秒
REFERENCE = [
    ("red", 2.0), ("pattern", 2.0), ("blue", 1.5), ("bars", 2.0),
    ("green", 1.5), ("fractal", 2.0), ("white", 1.5), ("red", 1.5),
]  # fmt: skip
PRODUCT_SHOTS = (4, 6)

# “实拍素材”：10 个文件，画面和参考视频互不相像；文件名以 product_ 开头的算产品出镜
FOOTAGE = [
    ("clip_gradients.mp4", "gradients", 4.0, {}),
    ("clip_rgb.mp4", "rgb", 4.0, {"audio": "tone"}),
    ("clip_yuv.mp4", "yuv", 4.0, {}),
    ("clip_wide.mp4", "testsrc", 4.0, {"size": (960, 540)}),  # 横拍，要裁成竖屏
    ("clip_gradients2.mp4", "gradients2", 4.0, {}),
    ("clip_magenta.mp4", "magenta", 3.0, {"audio": None}),  # 没有音轨
    ("clip_cyan.mp4", "cyan", 3.0, {}),
    ("clip_orange.mp4", "orange", 3.0, {}),
    ("product_yuv.mp4", "yuv", 5.0, {}),
    ("product_rgb.mp4", "rgb", 5.0, {}),
]


@dataclass
class Env:
    config: AppConfig
    engine: Engine
    storyboard_id: int
    scratch: Path


def run_all_jobs(env: Env) -> None:
    while run_once(env.engine, env.config):
        pass
    with Session(env.engine) as session:
        unfinished = [(job.type, job.error) for job in session.exec(select(Job)) if job.status != JOB_DONE]
    assert unfinished == []


@pytest.fixture(scope="module")
def env(tmp_path_factory) -> Env:
    root = tmp_path_factory.mktemp("remake")
    shutil.copytree(PROJECT_ROOT / "config", root / "config")
    shutil.copytree(PROJECT_ROOT / "personas", root / "personas")
    config = load_config(root=root)
    config.ensure_dirs()
    engine = make_engine(config.db_path)
    init_db(engine)
    env = Env(config=config, engine=engine, storyboard_id=0, scratch=root / "scratch")

    # 参考视频：导入、拆解，再存一版把第 4、6 个镜头标成产品出镜
    source = env.scratch / "reference.mp4"
    make_test_video(source, REFERENCE, audio=None)
    with Session(engine) as session:
        video, _job = import_video(session, config, file=source, filename="reference.mp4", label="commerce")
        video_id = video.id
    run_all_jobs(env)
    with Session(engine) as session:
        video = session.get(Video, video_id)
        doc = storyboard_store.load_version(config, storyboard_store.get_version(session, video_id))
        assert doc.shot_count == len(REFERENCE)
        shots = [s.model_copy(update={"product_visible": s.index in PRODUCT_SHOTS}) for s in doc.shots]
        row = storyboard_store.save_version(
            session, config, video, doc.model_copy(update={"shots": shots}), edited_by_user=True
        )
        env.storyboard_id = row.id

    yield env
    engine.dispose()


@pytest.fixture(autouse=True)
def _fast_encode(monkeypatch):
    monkeypatch.setattr(render, "X264_PRESET", "ultrafast")
    monkeypatch.setattr(render, "CLIP_PRESET", "ultrafast")


def tags_responder(call):
    """素材标签：文件名以 product_ 开头的算产品出镜。"""
    data = placeholder_data(call.schema)
    if call.schema.__name__ == "SegmentTags":
        data.update(who="一只猫", action="在喝水", product_visible="product_" in call.prompt, quality="好", quality_note="")
    return data


def use_llm(monkeypatch, responder) -> FakeLLM:
    llm = FakeLLM(responder=responder)
    monkeypatch.setattr(ingest, "get_llm", lambda config: llm)
    monkeypatch.setattr(pipeline, "get_llm", lambda config: llm)
    return llm


def make_project(env: Env, footage=FOOTAGE, *, copy_from: Path | None = None) -> int:
    """建一个项目并把素材入库。copy_from 给了就把那个文件当作唯一的素材。"""
    with Session(env.engine) as session:
        project = Project(
            storyboard_id=env.storyboard_id,
            product_name="Cat Fountain",
            selling_points=["quiet pump", "easy to clean", "2L tank"],
        )
        session.add(project)
        session.commit()
        project_id = project.id
        directory = store.project_dir(env.config, project_id)
        store.ensure_dirs(directory)
        if copy_from is not None:
            shutil.copyfile(copy_from, directory / "assets" / "borrowed.mp4")
            names = ["borrowed.mp4"]
        else:
            for name, scene, seconds, options in footage:
                make_test_video(directory / "assets" / name, [(scene, seconds)], **options)
                (directory / "assets" / name).with_suffix(".json").unlink()
            names = [name for name, *_rest in footage]
        for name in names:
            jobs.enqueue(session, "asset_ingest", {"project_id": project_id, "asset": name})
    run_all_jobs(env)
    return project_id


def remake(env: Env, project_id: int, **payload) -> dict:
    with Session(env.engine) as session:
        job_id = jobs.enqueue(session, "remake", {"project_id": project_id, **payload}).id
    run_all_jobs(env)
    with Session(env.engine) as session:
        return session.get(Job, job_id).result


def gap(shot: int, prompt: str = "") -> dict:
    return {"shot": shot, "segment_id": None, "in_point": None, "speed": 1.0, "crop": "9:16-center",
            "reason": "", "gap_need": "", "gap_ai_prompt": prompt}  # fmt: skip


def planning(assignments: list[dict], extra=None):
    """一个按结构分派的假模型：规划时返回给定的安排，其余结构可用 extra 指定。"""

    def responder(call):
        name = call.schema.__name__
        if name == "PlanProposal":
            return {"assignments": assignments}
        if extra and name in extra:
            return extra[name]
        return tags_responder(call)

    return responder


# ── 素材入库 ──


def test_assets_are_cut_tagged_and_indexed(env, monkeypatch):
    llm = use_llm(monkeypatch, tags_responder)
    project_id = make_project(env, [("two_takes.mp4", "gradients", 3.0, {}), ("product_long.mp4", "rgb", 14.0, {})])
    directory = store.project_dir(env.config, project_id)

    # 再加一个中间有硬切的素材
    make_test_video(directory / "assets" / "cut.mp4", [("yuv", 2.0), ("magenta", 3.0)])
    with Session(env.engine) as session:
        jobs.enqueue(session, "asset_ingest", {"project_id": project_id, "asset": "cut.mp4"})
    run_all_jobs(env)

    with Session(env.engine) as session:
        segments = store.list_segments(session, project_id)
    by_asset: dict[str, list[AssetSegment]] = {}
    for segment in segments:
        by_asset.setdefault(segment.path, []).append(segment)

    assert set(by_asset) == {"assets/two_takes.mp4", "assets/product_long.mp4", "assets/cut.mp4"}
    # 一个硬切 → 两个连续镜头，各自一个片段
    cut = by_asset["assets/cut.mp4"]
    assert [(round(s.start, 1), round(s.end, 1)) for s in cut] == [(0.0, 2.0), (2.0, 5.0)]
    assert [(s.tags["take_start"], s.tags["take_end"]) for s in cut] == [(s.start, s.end) for s in cut]
    # 14 秒的长镜头被均分成 3 段，但仍属于同一个连续镜头
    long = by_asset["assets/product_long.mp4"]
    assert len(long) == 3 and all(s.end - s.start <= ingest.MAX_SEGMENT_SEC for s in long)
    assert {(s.tags["take_start"], round(s.tags["take_end"])) for s in long} == {(0.0, 14)}
    assert all(s.tags["product_visible"] for s in long) and not any(s.tags["product_visible"] for s in cut)

    for segment in segments:
        name = segment.path.split("/", 1)[1]
        assert len(segment.tags["frames"]) == 3
        assert all((store.asset_frames_dir(directory, name) / frame).is_file() for frame in segment.tags["frames"])
        assert segment.tags["who"] == "一只猫" and segment.tags["quality"] == "好"
        assert (segment.tags["width"], segment.tags["height"]) == (540, 960)
    assert store.proxy_path(directory, "cut.mp4").is_file()
    # 每个片段调一次模型，带三张图
    tag_calls = [call for call in llm.calls if call.schema.__name__ == "SegmentTags"]
    assert len(tag_calls) == len(segments) and all(len(call.images) == 3 for call in tag_calls)

    # 重新入库同一个文件不会留下重复的片段
    with Session(env.engine) as session:
        jobs.enqueue(session, "asset_ingest", {"project_id": project_id, "asset": "cut.mp4"})
    run_all_jobs(env)
    with Session(env.engine) as session:
        assert len(store.list_segments(session, project_id)) == len(segments)


# ── 规划到合成 ──


COPY = {
    "lines": [
        {"shot": 1, "voiceover": "Does your cat walk right past her water bowl?", "subtitle": "She walks right past her bowl"},
        {"shot": 2, "voiceover": "Mine did, every single day.", "subtitle": "Every single day"},
        {"shot": 4, "voiceover": "So I set this up on the counter.", "subtitle": "So I set this up"},
        {"shot": 8, "voiceover": "Tap the cart if yours is picky too.", "subtitle": "Tap the cart"},
    ],
    "title": "My picky cat finally drinks water",
    "hashtags": ["#catsoftiktok", "pet fountain"],
}
RULES = {
    "verdicts": [
        {"id": "real_scene", "verdict": "pass", "note": "有人和猫出镜"},
        {"id": "claims_match_listing", "verdict": "unsure", "note": "需要对照商品详情页"},
    ]
}


def test_plan_to_render_with_synthetic_footage(env, monkeypatch):
    """验收：给一份分镜和约 10 段素材，产出可播放的 1080×1920 成片、edit_plan.json 和补拍清单。"""
    # 模型把第 3 个镜头（不出现产品）交给 AI，把第 6 个镜头（产品出镜）也想交给 AI；其余的交给规则配
    responder = planning(
        [gap(3, "soft morning light through a kitchen window"), gap(6, "a fountain on a counter")],
        {"CopyDraft": COPY, "RuleReview": RULES},
    )
    llm = use_llm(monkeypatch, responder)
    generator = FakeGenerator()
    monkeypatch.setattr(pipeline, "get_generator", lambda config: generator)

    project_id = make_project(env)
    directory = store.project_dir(env.config, project_id)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-t", "10", "-i", "sine=frequency=220",
         "-af", "volume=0.2", str(directory / "vo" / "take1.wav")],
        check=True,
    )  # fmt: skip

    result = remake(env, project_id)
    assert result["rendered"] is True and result["version"] == 1

    with Session(env.engine) as session:
        project = session.get(Project, project_id)
        row = session.exec(select(Render).where(Render.project_id == project_id)).one()
        segments = store.list_segments(session, project_id)
        _storyboard, doc = store.load_storyboard(session, env.config, project)
        assert project.status == PROJECT_REVIEW and row.approved is None

    # edit_plan.json：每个镜头要么在时间线上，要么在缺口里
    plan = store.load_plan(directory)
    validate_plan(plan, doc, segments)
    assert plan.project_id == store.project_code(project_id) and plan.storyboard.endswith("@2")
    assert [item.shot for item in plan.timeline] == [1, 2, 3, 4, 5, 7, 8]
    assert {gap_.shot: gap_.fill for gap_ in plan.gaps} == {3: "ai", 6: "reshoot"}  # 产品出镜的缺口只能补拍
    assert [(item.shot, item.origin, item.asset) for item in plan.timeline if item.origin == "ai"] == [
        (3, "ai", "gen/shot_03.mp4")
    ]
    assert generator.prompts == ["soft morning light through a kitchen window"]
    product_item = next(item for item in plan.timeline if item.shot == 4)
    assert product_item.asset.startswith("assets/product_")
    assert plan.audio.voiceover == "vo/take1.wav" and plan.audio.music is None
    assert {item.shot: item.text for item in plan.timeline if item.text} == {
        1: "She walks right past her bowl", 2: "Every single day", 4: "So I set this up", 8: "Tap the cart",
    }  # fmt: skip
    assert store.load_plan(directory, "renders/render_v1.plan.json") == plan
    assert [gap_.shot for gap_ in plan.reshoot] == [6]

    # 成片：能播、1080×1920、30fps、H.264、有声音，时长等于时间线的总长
    video = directory / row.path
    meta = probe(video)
    assert (meta.width, meta.height, round(meta.fps), meta.video_codec, meta.has_audio) == (1080, 1920, 30, "h264", True)
    assert meta.duration == pytest.approx(12.0, abs=0.1)  # 14 秒减去待补拍的 2 秒
    assert not (directory / "work").exists()

    # 文案
    copy_doc = store.load_copy(directory)
    assert copy_doc.title == "My picky cat finally drinks water" and copy_doc.hashtags == ["catsoftiktok", "petfountain"]
    assert copy_doc.overlap == 0.0

    # 质检
    report = QCReport.model_validate(row.qc_report)
    technical = {check.id: check for check in report.technical}
    assert {check.id: check.status for check in report.technical} == {
        "format": "pass", "duration": "pass", "loudness": "pass", "black_frames": "pass",
        "subtitle_safe_area": "pass", "ai_ratio": "pass",
    }  # fmt: skip
    assert "-14" in technical["loudness"].detail and "4 条字幕" in technical["subtitle_safe_area"].detail
    assert {check.id: check.status for check in report.differentiation} == {
        "frame_similarity": "pass",
        "copy_overlap": "pass",
    }, [check.detail for check in report.differentiation]
    rules = {check.id: check for check in report.rules}
    assert len(rules) == len(env.config.qc_rules.rules)
    assert rules["real_scene"].status == "pass" and rules["claims_match_listing"].status == "warn"
    assert rules["multi_angle"].status == "warn" and "没有检查" in rules["multi_angle"].detail
    assert report.passed and not report.blocking
    assert (report.ai_used, report.ai_shots) == (True, [3]) and report.ai_ratio == pytest.approx(1.5 / 12, abs=0.001)

    # 规则项只给模型看成片截图，不给参考视频的画面；规划和文案没有带图
    by_schema = {call.schema.__name__: call for call in llm.calls}
    assert len(by_schema["RuleReview"].images) == 8
    assert all("renders/render_v1.qc" in str(path) for path in by_schema["RuleReview"].images)
    assert by_schema["PlanProposal"].images == () and by_schema["CopyDraft"].images == ()

    # 再出一版：文案沿用（录音是照着它念的），版本号加一
    again = remake(env, project_id)
    assert again["version"] == 2
    assert [call.schema.__name__ for call in llm.calls].count("CopyDraft") == 1


def test_plan_and_render_never_open_the_reference_video(env, monkeypatch):
    """SPEC 第 2 节：规划和合成只读分镜 JSON，不读参考视频文件。把参考视频的文件挪走，照样能出片。"""
    use_llm(monkeypatch, tags_responder)
    project_id = make_project(env, FOOTAGE[:6])

    with Session(env.engine) as session:
        storyboard = session.get(Storyboard, env.storyboard_id)
        reference_dir = storyboard_store.video_dir(env.config, session.get(Video, storyboard.video_id))
    hidden = env.scratch / "hidden"
    hidden.mkdir(parents=True, exist_ok=True)
    moved = [path for path in reference_dir.iterdir() if path.name.startswith(("source.", "proxy."))]
    assert len(moved) == 2
    for path in moved:
        shutil.move(path, hidden / path.name)
    try:
        # 6 段素材里没有产品出镜的：第 4、6 个镜头进补拍清单，2/8 没超三成，照常出片
        result = remake(env, project_id)
    finally:
        for path in moved:
            shutil.move(hidden / path.name, path)

    assert result["rendered"] is True
    plan = store.load_plan(store.project_dir(env.config, project_id))
    assert [gap_.shot for gap_ in plan.reshoot] == [4, 6] and plan.ai_shots == []
    assert all(item.matched_by == "rule" for item in plan.timeline)


def test_render_handles_a_peaky_voiceover(env, tmp_path):
    """回归：录音的峰值很高、整体又偏轻时，响度归一会改用动态处理，曾经导致导出失败。"""
    from app.remake.schema import EditPlan, PlanAudio, TimelineItem

    directory = tmp_path / "p"
    make_test_video(directory / "assets" / "a.mp4", [("gradients", 3.0)], audio="tone")
    (directory / "vo").mkdir()
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-t", "4", "-i", "sine=frequency=220",
         "-af", "volume='if(between(t,1,1.03),8,0.25)':eval=frame", str(directory / "vo" / "peaky.wav")],
        check=True,
    )  # fmt: skip
    plan = EditPlan(
        project_id="p_0001",
        storyboard="v_0001@1",
        timeline=[TimelineItem(shot=1, origin="footage", asset="assets/a.mp4", in_point=0, out_point=3.0, text="Hi")],
        audio=PlanAudio(voiceover="vo/peaky.wav"),
    )
    settings = env.config.settings.remake

    result = render.render(plan, directory, directory / "renders" / "out.mp4", settings)

    assert result.voiceover_overrun == pytest.approx(1.0, abs=0.05)
    meta = probe(result.path)
    assert meta.has_audio and meta.duration == pytest.approx(3.0, abs=0.05)
    measured = render.measure_loudness(result.path, settings.loudness_lufs)
    assert measured is not None and abs(measured["input_i"] - settings.loudness_lufs) < 3


# ── 不该通过、不该出片的三种情况 ──


def test_reference_video_used_as_footage_fails_differentiation(env, monkeypatch):
    use_llm(monkeypatch, lambda call: {**tags_responder(call), "product_visible": True} if call.schema.__name__ == "SegmentTags" else tags_responder(call))
    with Session(env.engine) as session:
        storyboard = session.get(Storyboard, env.storyboard_id)
        reference = storyboard_store.source_path(
            storyboard_store.video_dir(env.config, session.get(Video, storyboard.video_id))
        )
    project_id = make_project(env, copy_from=reference)

    result = remake(env, project_id)
    assert result["rendered"] is True and result["qc_passed"] is False

    with Session(env.engine) as session:
        row = session.exec(select(Render).where(Render.project_id == project_id)).one()
    report = QCReport.model_validate(row.qc_report)
    similarity = next(check for check in report.differentiation if check.id == "frame_similarity")
    assert similarity.status == "fail" and "达到阈值" in similarity.detail
    assert report.blocking and not report.passed


def test_ai_share_over_the_limit_refuses_to_render(env, monkeypatch):
    # 第 1、2 个镜头（各 2 秒，都不出现产品）交给 AI：4 / 14 秒 ≈ 29%，超过 20%；缺口 2/8 没超三成
    use_llm(monkeypatch, planning([gap(1, "sunlight on a wooden floor"), gap(2, "curtains moving in the breeze")]))
    generator = FakeGenerator()
    monkeypatch.setattr(pipeline, "get_generator", lambda config: generator)
    project_id = make_project(env)

    result = remake(env, project_id)

    assert result["rendered"] is False
    assert result["ai_ratio"] == pytest.approx(4 / 14, abs=0.001) and result["gap_ratio"] == 0.25
    assert len(result["reasons"]) == 1 and "AI" in result["reasons"][0] and "29%" in result["reasons"][0]
    directory = store.project_dir(env.config, project_id)
    assert generator.prompts == [] and list((directory / "gen").iterdir()) == []  # 没有生成
    assert list((directory / "renders").iterdir()) == []  # 没有出片
    with Session(env.engine) as session:
        assert session.exec(select(Render).where(Render.project_id == project_id)).all() == []
        assert session.get(Project, project_id).status == PROJECT_NEEDS_RESHOOT
    plan = store.load_plan(directory)  # 规划照常写出来，供补拍参考
    assert {gap_.shot: gap_.fill for gap_ in plan.gaps} == {1: "ai", 2: "ai"} and plan.ai_shots == []


def test_too_many_gaps_refuses_to_render(env, monkeypatch):
    use_llm(monkeypatch, tags_responder)
    # 只有 5 段不含产品的短素材：8 个镜头里最多配上 5 个，缺口 3/8 = 37.5%
    project_id = make_project(env, [(name, scene, 2.2, options) for name, scene, _s, options in FOOTAGE[:5]])

    result = remake(env, project_id)

    assert result["rendered"] is False and result["gap_ratio"] == pytest.approx(3 / 8)
    assert "8 个镜头里有 3 个没有合适的素材" in result["reasons"][0]
    directory = store.project_dir(env.config, project_id)
    assert list((directory / "renders").iterdir()) == []
    with Session(env.engine) as session:
        assert session.get(Project, project_id).status == PROJECT_NEEDS_RESHOOT
    plan = store.load_plan(directory)
    assert len(plan.gaps) == 3 and all(gap_.fill == "reshoot" for gap_ in plan.gaps)
    assert {4, 6} <= {gap_.shot for gap_ in plan.gaps}


def test_remake_without_assets_fails_with_a_clear_message(env):
    with Session(env.engine) as session:
        project = Project(storyboard_id=env.storyboard_id, product_name="Cat Fountain", selling_points=["a", "b", "c"])
        session.add(project)
        session.commit()
        job_id = jobs.enqueue(session, "remake", {"project_id": project.id}).id
    while run_once(env.engine, env.config):
        pass
    with Session(env.engine) as session:
        job = session.get(Job, job_id)
        assert job.status == "failed" and "还没有入库的素材" in job.error
        session.delete(job)  # 不让它影响后面的测试对“任务都跑完了”的检查
        session.commit()
