"""M1 的第一道关：合成视频的镜头边界误差不超过 0.2 秒，碎片会被合并。"""

from __future__ import annotations

import json

import pytest

from app.storyboard.probe import PROXY_FPS, VideoError, make_proxy, probe
from app.storyboard.shots import detect_shots, merge_fragments, spans_from_cuts
from tests.fixtures.make_video import make_test_video

TOLERANCE = 0.2
THRESHOLD = 27.0


def _assert_boundaries(spans, expected_cuts, duration):
    found = [start for start, _ in spans[1:]]
    assert len(found) == len(expected_cuts), f"应有 {len(expected_cuts)} 个切点，检测到 {found}"
    for got, want in zip(found, expected_cuts):
        assert abs(got - want) <= TOLERANCE, f"切点 {want}s 检测成了 {got}s"
    assert spans[0][0] == 0.0
    assert abs(spans[-1][1] - duration) <= TOLERANCE
    for (_, end), (start, _) in zip(spans, spans[1:]):
        assert end == start  # 首尾相接，没有空隙


def test_fixture_writes_cut_times_next_to_video(tmp_path):
    info = make_test_video(tmp_path / "clip.mp4")
    assert json.loads((tmp_path / "clip.json").read_text()) == info
    assert info["cuts"] == [2.0, 5.0, 6.5, 9.0]
    assert info["duration"] == 11.0


def test_probe_reads_metadata(tmp_path):
    make_test_video(tmp_path / "clip.mp4", [("red", 1.0), ("blue", 1.5)], size=(360, 640), fps=25, audio=None)
    meta = probe(tmp_path / "clip.mp4")
    assert (meta.width, meta.height) == (360, 640)
    assert meta.fps == pytest.approx(25)
    assert meta.duration == pytest.approx(2.5, abs=0.05)
    assert meta.has_audio is False
    assert meta.video_codec == "h264"


def test_probe_rejects_non_video(tmp_path):
    bad = tmp_path / "notes.mp4"
    bad.write_text("这不是视频")
    with pytest.raises(VideoError):
        probe(bad)
    with pytest.raises(VideoError, match="找不到"):
        probe(tmp_path / "missing.mp4")


def test_proxy_is_30fps_and_keeps_audio(tmp_path):
    make_test_video(tmp_path / "clip.mp4", [("red", 1.0), ("blue", 1.0)], size=(1080, 1920), fps=24, audio="tone")
    meta = make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    assert meta.fps == pytest.approx(PROXY_FPS)
    assert (meta.width, meta.height) == (720, 1280)  # 短边缩到 720
    assert meta.has_audio is True
    assert meta.duration == pytest.approx(2.0, abs=0.1)


def test_proxy_does_not_upscale_small_or_landscape_video(tmp_path):
    make_test_video(tmp_path / "small.mp4", [("red", 1.0)], size=(360, 640), audio=None)
    meta = make_proxy(tmp_path / "small.mp4", tmp_path / "small_proxy.mp4")
    assert (meta.width, meta.height) == (360, 640)

    make_test_video(tmp_path / "wide.mp4", [("red", 1.0)], size=(1920, 1080), audio=None)
    meta = make_proxy(tmp_path / "wide.mp4", tmp_path / "wide_proxy.mp4")
    assert (meta.width, meta.height) == (1280, 720)


@pytest.mark.parametrize("fps", [30, 25, 60])
def test_boundary_error_within_tolerance(tmp_path, fps):
    info = make_test_video(tmp_path / "clip.mp4", fps=fps)
    meta = make_proxy(tmp_path / "clip.mp4", tmp_path / "proxy.mp4")
    spans = detect_shots(tmp_path / "proxy.mp4", meta.duration, threshold=THRESHOLD, min_sec=0.3)
    _assert_boundaries(spans, info["cuts"], info["duration"])


def test_many_short_shots(tmp_path):
    scenes = ["red", "blue", "yellow", "green", "white", "bars", "red", "fractal", "blue", "yellow"]
    info = make_test_video(tmp_path / "fast.mp4", [(s, 0.8) for s in scenes])
    meta = make_proxy(tmp_path / "fast.mp4", tmp_path / "proxy.mp4")
    spans = detect_shots(tmp_path / "proxy.mp4", meta.duration, threshold=THRESHOLD, min_sec=0.3)
    assert len(spans) == 10
    _assert_boundaries(spans, info["cuts"], info["duration"])


def test_single_shot_video_is_one_shot(tmp_path):
    make_test_video(tmp_path / "one.mp4", [("pattern", 4.0)])
    meta = make_proxy(tmp_path / "one.mp4", tmp_path / "proxy.mp4")
    spans = detect_shots(tmp_path / "proxy.mp4", meta.duration, threshold=THRESHOLD, min_sec=0.3)
    assert len(spans) == 1
    assert spans[0][0] == 0.0 and spans[0][1] == pytest.approx(4.0, abs=0.1)


def test_fragment_in_real_video_is_merged_into_previous_shot(tmp_path):
    # 2 秒红 → 0.2 秒白（碎片）→ 2 秒蓝：碎片应并入前一个镜头
    info = make_test_video(tmp_path / "flash.mp4", [("red", 2.0), ("white", 0.2), ("blue", 2.0)])
    meta = make_proxy(tmp_path / "flash.mp4", tmp_path / "proxy.mp4")

    raw = detect_shots(tmp_path / "proxy.mp4", meta.duration, threshold=THRESHOLD, min_sec=0.0)
    assert len(raw) == 3, f"不合并时应看到 3 段：{raw}"

    spans = detect_shots(tmp_path / "proxy.mp4", meta.duration, threshold=THRESHOLD, min_sec=0.3)
    assert len(spans) == 2
    assert abs(spans[0][1] - info["cuts"][1]) <= TOLERANCE  # 第一个镜头延长到 2.2s
    assert all(end - start >= 0.3 for start, end in spans)


def test_merge_fragments_rules():
    # 中间的碎片并入前一个
    assert merge_fragments([(0, 2), (2, 2.2), (2.2, 5)], 0.3) == [(0, 2.2), (2.2, 5)]
    # 开头的碎片并入后一个
    assert merge_fragments([(0, 0.1), (0.1, 3), (3, 5)], 0.3) == [(0, 3), (3, 5)]
    # 连续几个碎片
    assert merge_fragments([(0, 2), (2, 2.1), (2.1, 2.2), (2.2, 4)], 0.3) == [(0, 2.2), (2.2, 4)]
    # 结尾的碎片
    assert merge_fragments([(0, 2), (2, 4), (4, 4.25)], 0.3) == [(0, 2), (2, 4.25)]
    # 刚好等于下限的不算碎片
    assert merge_fragments([(0, 2), (2, 2.3), (2.3, 5)], 0.3) == [(0, 2), (2, 2.3), (2.3, 5)]
    # 整条视频比下限还短时保留为一个镜头
    assert merge_fragments([(0, 0.1), (0.1, 0.2)], 0.3) == [(0, 0.2)]
    assert merge_fragments([(0, 0.2)], 0.3) == [(0, 0.2)]


def test_spans_from_cuts_ignores_out_of_range_cuts():
    assert spans_from_cuts([2.0, 5.0], 8.0) == [(0.0, 2.0), (2.0, 5.0), (5.0, 8.0)]
    assert spans_from_cuts([], 8.0) == [(0.0, 8.0)]
    assert spans_from_cuts([0.0, 9.0, 3.0], 8.0) == [(0.0, 3.0), (3.0, 8.0)]
