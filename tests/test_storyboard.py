"""M1：抽帧、转写、逐镜头描述，以及假模型下端到端产出能通过校验的 storyboard.json。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import pytest
from sqlmodel import Session, select

from app.db.models import JOB_DONE, JOB_FAILED, Job, Storyboard, Video
from app.llm.fake import FakeLLM
from app.storyboard import store
from app.storyboard.frames import extract_frames, frame_name, pick_frame_numbers
from app.storyboard.importer import import_video
from app.storyboard.pipeline import run_storyboard
from app.storyboard.probe import VideoError, make_proxy
from app.storyboard.schema import ShotDescription, StoryboardDoc, StructureAnalysis
from app.storyboard.transcribe import Transcript, Word, speech_by_shot, transcribe_video
from app.worker import run_once
from tests.fixtures.make_video import make_test_video

SMALL = (360, 640)
FIVE_SHOTS = [("red", 1.0), ("blue", 1.5), ("yellow", 1.0), ("green", 1.2), ("white", 1.3)]


class FakeTranscriber:
    def __init__(self, words: list[Word] | None = None) -> None:
        self.words = words or []
        self.calls: list[Path] = []

    def transcribe(self, media: Path) -> Transcript:
        self.calls.append(media)
        return Transcript(language="en", words=self.words)


# ── 抽帧 ──


def test_pick_frame_numbers_stay_inside_the_shot():
    first, middle, last = pick_frame_numbers(2.0, 5.0)  # 第 60–149 帧
    assert 60 <= first < middle < last <= 149
    assert first > 60 and last < 149  # 首尾往里收，避开切换瞬间
    assert pick_frame_numbers(0.0, 1 / 30) == [0, 0, 0]  # 只有一帧的镜头
    assert pick_frame_numbers(9.9, 10.0, total_frames=299)[-1] <= 298


def test_frames_come_from_the_right_shot(tmp_path):
    make_test_video(tmp_path / "clip.mp4", [("red", 1.0), ("blue", 1.0), ("green", 1.0)], size=SMALL, audio=None)
    make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    spans = [(0.0, 1.0), (1.0, 2.0), (2.0, 3.0)]

    names = extract_frames(tmp_path / "proxy.mp4", spans, tmp_path / "frames")

    assert [len(n) for n in names] == [3, 3, 3]
    strongest_channel = {0: 2, 1: 0, 2: 1}  # OpenCV 是 BGR：红=2，蓝=0，绿=1
    for shot, frame_names in enumerate(names):
        for name in frame_names:
            image = cv2.imread(str(tmp_path / "frames" / name))
            assert image is not None
            means = image.reshape(-1, 3).mean(axis=0)
            assert means.argmax() == strongest_channel[shot], f"镜头 {shot + 1} 的 {name} 颜色不对：{means}"


def test_frames_are_named_by_time_and_not_re_extracted(tmp_path):
    make_test_video(tmp_path / "clip.mp4", [("red", 2.0)], size=SMALL, audio=None)
    make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    assert frame_name(12.345) == "f_0012345.jpg"

    (names,) = extract_frames(tmp_path / "proxy.mp4", [(0.0, 2.0)], tmp_path / "frames")
    stamp = (tmp_path / "frames" / names[0]).stat().st_mtime_ns
    (again,) = extract_frames(tmp_path / "proxy.mp4", [(0.0, 2.0)], tmp_path / "frames")
    assert again == names
    assert (tmp_path / "frames" / names[0]).stat().st_mtime_ns == stamp


# ── 转写 ──


@pytest.mark.parametrize("audio", [None, "silence"])
def test_no_voice_returns_empty_without_loading_the_model(tmp_path, audio):
    make_test_video(tmp_path / "clip.mp4", [("red", 1.0)], size=SMALL, audio=audio)
    meta = make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    transcriber = FakeTranscriber([Word(start=0, end=1, text="should-not-appear")])

    transcript = transcribe_video(tmp_path / "proxy.mp4", meta, transcriber, tmp_path / "transcript.json")

    assert transcript.words == []
    assert transcriber.calls == []
    assert json.loads((tmp_path / "transcript.json").read_text()) == {"language": None, "words": []}


def test_audible_track_is_transcribed_and_saved(tmp_path):
    make_test_video(tmp_path / "clip.mp4", [("red", 2.0)], size=SMALL, audio="tone")
    meta = make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    words = [Word(start=0.2, end=0.5, text="my"), Word(start=0.5, end=0.9, text="cat")]
    transcriber = FakeTranscriber(words)

    transcript = transcribe_video(tmp_path / "proxy.mp4", meta, transcriber, tmp_path / "transcript.json")

    assert transcriber.calls == [tmp_path / "proxy.mp4"]
    assert transcript.text == "my cat"
    saved = Transcript.model_validate_json((tmp_path / "transcript.json").read_text())
    assert saved.words == words and saved.language == "en"


def test_words_are_assigned_to_shots_by_midpoint():
    spans = [(0.0, 2.0), (2.0, 4.0), (4.0, 6.0)]
    words = [
        Word(start=0.1, end=0.4, text="my"),
        Word(start=1.8, end=2.1, text="cat"),  # 中点 1.95，归第一个镜头
        Word(start=1.9, end=2.3, text="hates"),  # 中点 2.1，归第二个
        Word(start=5.8, end=6.3, text="bowls"),  # 中点略超出结尾，归最后一个
    ]
    assert speech_by_shot(words, spans) == ["my cat", "hates", "bowls"]
    assert speech_by_shot([], spans) == ["", "", ""]


# ── 端到端：假模型 ──


def _prepare(tmp_path, segments=FIVE_SHOTS, audio="silence") -> tuple[Path, dict]:
    directory = tmp_path / "v_0001"
    directory.mkdir()
    info = make_test_video(directory / "source.mp4", segments, size=SMALL, audio=audio)
    (directory / "source.json").unlink()
    return directory, info


def test_pipeline_produces_valid_storyboard_with_fake_llm(tmp_path, config):
    directory, info = _prepare(tmp_path)
    llm = FakeLLM()
    stages: list[tuple[float, str]] = []

    doc = run_storyboard(
        directory,
        code="v_0001",
        caption="my cat hates every water bowl",
        config=config,
        llm=llm,
        transcriber=FakeTranscriber(),
        progress=lambda fraction, stage: stages.append((fraction, stage)),
    )

    # 结构能通过校验，并且经得起存取
    assert StoryboardDoc.model_validate_json(doc.model_dump_json()) == doc
    assert (doc.video_id, doc.shot_count) == ("v_0001", 5)
    assert doc.duration == pytest.approx(info["duration"], abs=0.1)

    # 镜头边界和已知切点一致
    for shot, cut in zip(doc.shots[1:], info["cuts"]):
        assert abs(shot.start - cut) <= 0.2
    assert [s.index for s in doc.shots] == [1, 2, 3, 4, 5]

    # 每个镜头 3 帧都在磁盘上，其他产物也在
    for shot in doc.shots:
        assert len(shot.frames) == 3
        assert all((directory / "frames" / name).is_file() for name in shot.frames)
    assert (directory / "proxy.mp4").is_file()
    assert (directory / "transcript.json").is_file()

    # 模型被调用：每个镜头一次（带 3 张图），加一次整体结构（不带图）
    shot_calls = [c for c in llm.calls if c.schema is ShotDescription]
    structure_calls = [c for c in llm.calls if c.schema is StructureAnalysis]
    assert len(shot_calls) == 5 and len(structure_calls) == 1
    assert all(len(c.images) == 3 for c in shot_calls)
    assert structure_calls[0].images == ()
    assert "my cat hates every water bowl" in shot_calls[0].prompt

    # 进度单调上升，最后停在结构分析
    fractions = [f for f, _ in stages]
    assert fractions == sorted(fractions) and 0 < fractions[0] < fractions[-1] < 1
    assert any(stage == "描述镜头 5/5" for _, stage in stages)


def test_pipeline_puts_speech_into_the_right_shots(tmp_path, config):
    directory, _ = _prepare(tmp_path, [("red", 2.0), ("blue", 2.0)], audio="tone")
    words = [Word(start=0.3, end=0.8, text="watch"), Word(start=0.8, end=1.2, text="this"), Word(start=2.4, end=3.0, text="wow")]
    llm = FakeLLM()

    doc = run_storyboard(
        directory, code="v_0001", caption="", config=config, llm=llm, transcriber=FakeTranscriber(words)
    )

    assert [s.speech for s in doc.shots] == ["watch this", "wow"]
    prompts = {c.prompt for c in llm.calls if c.schema is ShotDescription}
    assert any("'watch this'" in p for p in prompts) and any("'wow'" in p for p in prompts)
    assert "watch this" in next(c.prompt for c in llm.calls if c.schema is StructureAnalysis)


def test_pipeline_uses_model_answers(tmp_path, config):
    directory, _ = _prepare(tmp_path, [("red", 1.5), ("blue", 1.5)])

    def responder(call):
        if call.schema is ShotDescription:
            first = "第 1/2 个镜头" in call.prompt
            return {
                "shot_size": "特写" if first else "全景",
                "camera": "手持",
                "subject_action": "猫把水碗推下桌" if first else "猫用饮水机喝水",
                "on_screen_text": "my cat hates every water bowl" if first else "",
                "audio": "原声",
                "role": "hook" if first else "demo",
                "product_visible": not first,
                "remake_note": "任何捣乱瞬间都能替代" if first else "拍到出水口",
            }
        return {"hook_type": "反差开场", "segments": ["hook", "demo"], "pacing": "前快后慢", "summary": "先闯祸再给解法"}

    doc = run_storyboard(
        directory, code="v_0001", caption="", config=config, llm=FakeLLM(responder=responder), transcriber=FakeTranscriber()
    )

    assert [(s.shot_size, s.role, s.product_visible) for s in doc.shots] == [("特写", "hook", False), ("全景", "demo", True)]
    assert doc.shots[0].on_screen_text == "my cat hates every water bowl"
    assert doc.structure.hook_type == "反差开场"
    assert doc.structure.segments == ["hook", "demo"]


def test_storyboard_doc_rejects_inconsistent_shots():
    shot = {"index": 1, "start": 0.0, "end": 2.0, "duration": 2.0, "shot_size": "特写", "role": "hook"}
    good = {"video_id": "v_1", "duration": 2.0, "shot_count": 1, "structure": {}, "shots": [shot]}
    StoryboardDoc.model_validate(good)

    for broken in (
        {**good, "shot_count": 2},
        {**good, "shots": [{**shot, "index": 2}]},
        {**good, "shots": [{**shot, "duration": 5.0}]},
        {**good, "shots": [{**shot, "start": 0.5, "duration": 1.5}]},
        {**good, "duration": 9.0},
        {**good, "shots": [{**shot, "shot_size": "大特写"}]},
        {**good, "shots": [{**shot, "role": "intro"}]},
    ):
        with pytest.raises(ValueError):
            StoryboardDoc.model_validate(broken)


# ── 导入 + 后台任务 ──


def _import(tmp_path, engine, config, segments=FIVE_SHOTS, filename="cat-bowl.mp4", label="viral"):
    upload = tmp_path / "upload.bin"
    make_test_video(upload.with_suffix(".mp4"), segments, size=SMALL)
    upload.with_suffix(".mp4").rename(upload)
    with Session(engine) as session:
        video, job = import_video(session, config, file=upload, filename=filename, label=label)
        return video.id, job.id


def test_import_then_job_runs_to_done(tmp_path, engine, config):
    config.ensure_dirs()
    video_id, job_id = _import(tmp_path, engine, config)

    with Session(engine) as session:
        video = session.get(Video, video_id)
        assert video.local_path == "library/viral/v_0001"
        assert video.caption == "cat-bowl"
        assert session.get(Job, job_id).payload == {"video_id": video_id}
    directory = config.data_dir / "library/viral/v_0001"
    assert (directory / "source.mp4").is_file()
    assert not (tmp_path / "upload.bin").exists()  # 临时文件被移进库里

    assert run_once(engine, config) is True

    with Session(engine) as session:
        job = session.get(Job, job_id)
        assert job.status == JOB_DONE, job.error
        assert job.progress == 1.0
        assert job.result["shot_count"] == 5 and job.result["version"] == 1
        row = session.exec(select(Storyboard)).one()
        assert (row.video_id, row.version, row.edited_by_user) == (video_id, 1, False)
        assert row.json_path == "library/viral/v_0001/storyboard.v1.json"
        assert session.get(Video, video_id).duration == pytest.approx(6.0, abs=0.1)

    for name in ("source.mp4", "proxy.mp4", "transcript.json", "storyboard.json", "storyboard.v1.json"):
        assert (directory / name).is_file(), name
    assert len(list((directory / "frames").glob("*.jpg"))) == 15
    doc = StoryboardDoc.model_validate_json((directory / "storyboard.json").read_text())
    assert doc.shot_count == 5 and doc.video_id == "v_0001"


def test_rerun_saves_a_new_version_and_keeps_the_old_one(tmp_path, engine, config):
    from app import jobs

    config.ensure_dirs()
    video_id, _ = _import(tmp_path, engine, config, [("red", 1.0), ("blue", 1.0)])
    run_once(engine, config)
    with Session(engine) as session:
        jobs.enqueue(session, "storyboard", {"video_id": video_id})
    run_once(engine, config)

    with Session(engine) as session:
        versions = store.list_versions(session, video_id)
        assert [v.version for v in versions] == [1, 2]
        assert store.get_version(session, video_id).version == 2
        assert store.get_version(session, video_id, 1).version == 1
    directory = config.data_dir / "library/viral/v_0001"
    assert (directory / "storyboard.v1.json").is_file() and (directory / "storyboard.v2.json").is_file()


def test_import_rejects_bad_files(tmp_path, engine, config):
    config.ensure_dirs()
    fake = tmp_path / "fake.mp4"
    fake.write_text("not a video")
    with Session(engine) as session:
        with pytest.raises(VideoError):
            import_video(session, config, file=fake, filename="fake.mp4", label="viral")
        with pytest.raises(VideoError, match="只支持"):
            import_video(session, config, file=fake, filename="notes.txt", label="viral")
        with pytest.raises(VideoError, match="分类"):
            import_video(session, config, file=fake, filename="fake.mp4", label="other")
        assert session.exec(select(Video)).all() == []  # 没有留下半条记录


def test_job_fails_cleanly_when_source_is_gone(tmp_path, engine, config):
    config.ensure_dirs()
    video_id, job_id = _import(tmp_path, engine, config, [("red", 1.0)])
    (config.data_dir / "library/viral/v_0001/source.mp4").unlink()
    while run_once(engine, config):
        pass
    with Session(engine) as session:
        job = session.get(Job, job_id)
        assert job.status == JOB_FAILED and job.attempts == 3
        assert "没有原视频" in job.error


# ── 真实的音频解码与转写 ──


def test_load_audio_decodes_to_16k_mono(tmp_path):
    from app.storyboard.transcribe import WHISPER_SAMPLE_RATE, load_audio

    make_test_video(tmp_path / "clip.mp4", [("red", 2.0)], size=SMALL, audio="tone")
    samples = load_audio(tmp_path / "clip.mp4")
    assert samples.dtype.name == "float32" and samples.ndim == 1
    assert len(samples) == pytest.approx(2.0 * WHISPER_SAMPLE_RATE, rel=0.05)
    assert abs(samples).max() > 0.05  # 不是静音

    make_test_video(tmp_path / "mute.mp4", [("red", 1.0)], size=SMALL, audio=None)
    with pytest.raises(VideoError, match="解码音轨"):
        load_audio(tmp_path / "mute.mp4")


_SPEECH_SAMPLE = Path("/usr/share/sounds/alsa/Front_Center.wav")  # Ubuntu 自带的一句英语 “Front center”
_WHISPER_CACHE = Path.home() / ".cache/huggingface/hub/models--Systran--faster-whisper-small"


@pytest.mark.skipif(
    not (_SPEECH_SAMPLE.is_file() and _WHISPER_CACHE.is_dir()),
    reason="需要系统自带的语音样本和已下载的 faster-whisper small 模型",
)
def test_real_whisper_gives_word_timestamps(tmp_path):
    import subprocess

    from app.storyboard.transcribe import WhisperTranscriber

    # 3 秒画面，语音从第 1 秒开始
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "lavfi", "-t", "3", "-i", "color=c=red:s=360x640:r=30",
        "-i", str(_SPEECH_SAMPLE),
        "-filter_complex", "[1:a]adelay=1000:all=1,apad=whole_dur=3[a]",
        "-map", "0:v", "-map", "[a]", "-t", "3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
        str(tmp_path / "speech.mp4"),
    ]  # fmt: skip
    subprocess.run(cmd, check=True)

    transcript = WhisperTranscriber("small", "cpu").transcribe(tmp_path / "speech.mp4")

    assert [w.text.lower().strip(".,") for w in transcript.words] == ["front", "center"]
    assert transcript.language == "en"
    # 时间戳大致对得上语音出现的位置。Whisper 对静音后第一个词的起点会偏早零点几秒，所以留了余量。
    assert 0.5 <= transcript.words[0].start <= 1.6
    assert transcript.words[0].end <= transcript.words[1].start + 0.05
    assert speech_by_shot(transcript.words, [(0.0, 0.5), (0.5, 3.0)]) == ["", transcript.text]
