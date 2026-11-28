"""M1 的操作台部分：上传导入、拆解进度、分镜页、合并 / 拆分 / 改字段 / 存新版本、导出。"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db.models import JOB_QUEUED, Job, Storyboard, Video
from app.storyboard import store
from app.storyboard.schema import StoryboardDoc
from app.web.main import create_app
from app.worker import run_once
from tests.fixtures.make_video import make_test_video

SEGMENTS = [("red", 1.0), ("blue", 2.0), ("yellow", 1.0), ("white", 2.0)]


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app, follow_redirects=False) as client:
        yield client
    app.state.engine.dispose()


def upload(client, tmp_path, segments=SEGMENTS, filename="cat-fountain.mp4", **data):
    path = tmp_path / "upload.mp4"
    make_test_video(path, segments, size=(360, 640))
    with path.open("rb") as handle:
        return client.post(
            "/storyboards/import",
            files={"file": (filename, handle, "video/mp4")},
            data={"label": "commerce", "caption": "猫咪饮水机", **data},
        )


@pytest.fixture
def video_id(client, tmp_path, config) -> int:
    """一条已经拆解完的视频。"""
    assert upload(client, tmp_path).status_code == 303
    assert run_once(client.app.state.engine, config) is True
    with Session(client.app.state.engine) as session:
        return session.exec(select(Video)).one().id


def current_doc(client, config, video_id, version=None) -> StoryboardDoc:
    with Session(client.app.state.engine) as session:
        return store.load_version(config, store.get_version(session, video_id, version))


def form_for(doc: StoryboardDoc, base_version: int, action: str, **overrides) -> dict:
    """照页面上的表单拼一份提交数据。overrides 的键形如 "s2.role"、"hook_type"。"""
    data = {
        "shot_count": str(doc.shot_count),
        "base_version": str(base_version),
        "action": action,
        "hook_type": doc.structure.hook_type,
        "pacing": doc.structure.pacing,
        "summary": doc.structure.summary,
    }
    for shot in doc.shots:
        for name in ("shot_size", "camera", "role", "subject_action", "on_screen_text", "speech", "audio", "remake_note"):
            data[f"s{shot.index}.{name}"] = getattr(shot, name)
        if shot.product_visible:
            data[f"s{shot.index}.product_visible"] = "on"
    for key, value in overrides.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


# ── 导入 ──


def test_upload_imports_video_and_queues_job(client, tmp_path, config):
    response = upload(client, tmp_path)
    assert response.status_code == 303 and response.headers["location"] == "/storyboards"

    with Session(client.app.state.engine) as session:
        video = session.exec(select(Video)).one()
        job = session.exec(select(Job)).one()
        assert (video.label, video.caption, video.local_path) == ("commerce", "猫咪饮水机", "library/commerce/v_0001")
        assert (job.type, job.status, job.payload) == ("storyboard", JOB_QUEUED, {"video_id": video.id})
    assert (config.data_dir / "library/commerce/v_0001/source.mp4").is_file()
    assert list(config.data_dir.glob(".upload-*")) == []  # 没有留下临时文件

    page = client.get("/storyboards").text
    assert "猫咪饮水机" in page and "排队中" in page
    assert 'hx-trigger="every 2s"' in page  # 有任务在跑时列表自动刷新


def test_upload_of_non_video_shows_error_and_stores_nothing(client, tmp_path, config):
    response = client.post(
        "/storyboards/import",
        files={"file": ("notes.mp4", b"this is not a video", "video/mp4")},
        data={"label": "viral"},
    )
    assert response.status_code == 400
    assert 'role="alert"' in response.text
    with Session(client.app.state.engine) as session:
        assert session.exec(select(Video)).all() == []
        assert session.exec(select(Job)).all() == []
    assert list(config.data_dir.glob(".upload-*")) == []


def test_list_stops_polling_when_nothing_is_running(client, video_id):
    page = client.get("/storyboards").text
    assert "已拆解" in page and "第 1 版" in page
    assert 'hx-trigger="every 2s"' not in page
    assert "/media/library/commerce/v_0001/frames/f_" in page  # 缩略图


def test_failed_job_shows_its_error(client, tmp_path, config):
    upload(client, tmp_path)
    (config.data_dir / "library/commerce/v_0001/source.mp4").unlink()
    while run_once(client.app.state.engine, config):
        pass
    assert "拆解失败" in client.get("/storyboards").text
    detail = client.get("/storyboards/1").text
    assert "拆解失败" in detail and "没有原视频" in detail and "重新拆解" in detail


# ── 分镜页 ──


def test_detail_shows_summary_and_every_shot(client, video_id):
    response = client.get(f"/storyboards/{video_id}")
    assert response.status_code == 200
    html = response.text
    # 顶部：总镜头数、总时长、平均镜头时长
    assert re.search(r"<dt>镜头数</dt><dd>4</dd>", html)
    assert re.search(r"<dt>总时长</dt><dd>6\.0<small> 秒</small></dd>", html)
    assert re.search(r"<dt>平均镜头时长</dt><dd>1\.5<small> 秒</small></dd>", html)
    # 每个镜头一行：缩略图 + 字段
    assert len(re.findall(r'<article class="panel shot" id="shot-\d+">', html)) == 4
    assert len(re.findall(r'<img src="/media/library/commerce/v_0001/frames/f_\d+\.jpg"', html)) == 12
    for field in ("shot_size", "camera", "role", "product_visible", "subject_action", "on_screen_text", "speech", "audio", "remake_note"):
        assert f'name="s1.{field}"' in html
    assert "1.00–3.00 秒" in html
    assert 'value="merge:4"' not in html  # 最后一镜没有“与下一镜合并”


def test_frames_and_proxy_are_served_but_database_is_not(client, video_id, config):
    doc = current_doc(client, config, video_id)
    assert client.get(f"/media/library/commerce/v_0001/frames/{doc.shots[0].frames[0]}").status_code == 200
    assert client.get("/media/library/commerce/v_0001/proxy.mp4").status_code == 200
    assert client.get("/media/app.db").status_code == 404
    assert client.get("/media/library/../app.db").status_code == 404


def test_unknown_video_or_version_is_404(client, video_id):
    assert client.get("/storyboards/999").status_code == 404
    assert client.get(f"/storyboards/{video_id}?v=9").status_code == 404
    assert client.get(f"/storyboards/{video_id}/export.md?v=9").status_code == 404


# ── 修改 ──


def test_edit_fields_and_save_as_new_version(client, video_id, config):
    doc = current_doc(client, config, video_id)
    data = form_for(
        doc, 1, "save",
        **{"s2.subject_action": "猫凑近饮水机喝水", "s2.role": "demo", "s2.shot_size": "全景",
           "s2.product_visible": "on", "s4.role": "cta", "hook_type": "反差开场"},
    )  # fmt: skip

    response = client.post(f"/storyboards/{video_id}/edit", data=data)
    assert response.status_code == 303 and response.headers["location"] == f"/storyboards/{video_id}?saved=2"

    with Session(client.app.state.engine) as session:
        rows = store.list_versions(session, video_id)
        assert [(r.version, r.edited_by_user) for r in rows] == [(1, False), (2, True)]
    v2 = current_doc(client, config, video_id)
    assert (v2.shots[1].subject_action, v2.shots[1].role, v2.shots[1].shot_size, v2.shots[1].product_visible) == (
        "猫凑近饮水机喝水", "demo", "全景", True,
    )  # fmt: skip
    assert v2.structure.hook_type == "反差开场"
    assert v2.structure.segments == ["hook", "demo", "hook", "cta"]  # 按各镜头的作用重新生成
    # 第 1 版原样保留，storyboard.json 跟着最新版
    assert current_doc(client, config, video_id, 1) == doc
    directory = config.data_dir / "library/commerce/v_0001"
    assert (directory / "storyboard.json").read_text() == (directory / "storyboard.v2.json").read_text()

    page = client.get(f"/storyboards/{video_id}?saved=2").text
    assert "已保存为第 2 版" in page and "猫凑近饮水机喝水" in page


def test_unchecked_product_box_saves_false(client, video_id, config):
    doc = current_doc(client, config, video_id)
    client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "save", **{"s1.product_visible": "on"}))
    v2 = current_doc(client, config, video_id)
    assert v2.shots[0].product_visible is True
    client.post(f"/storyboards/{video_id}/edit", data=form_for(v2, 2, "save", **{"s1.product_visible": None}))
    assert current_doc(client, config, video_id).shots[0].product_visible is False


def test_merge_goes_to_draft_then_save_commits(client, video_id, config):
    doc = current_doc(client, config, video_id)
    directory = config.data_dir / "library/commerce/v_0001"

    # 合并时同一次提交里改过的字段也要保住
    data = form_for(doc, 1, "merge:2", **{"s1.remake_note": "开头要有反差"})
    response = client.post(f"/storyboards/{video_id}/edit", data=data)
    assert response.status_code == 303 and response.headers["location"].endswith("#shot-2")

    # 还没有新版本，只有草稿
    with Session(client.app.state.engine) as session:
        assert len(store.list_versions(session, video_id)) == 1
    draft = store.load_draft(directory)
    assert draft.shot_count == 3
    assert (draft.shots[1].start, draft.shots[1].end) == (doc.shots[1].start, doc.shots[2].end)
    assert draft.shots[0].remake_note == "开头要有反差"
    assert len(draft.shots[1].frames) == 3  # 合并后的镜头重新抽了帧
    assert all((directory / "frames" / name).is_file() for name in draft.shots[1].frames)

    page = client.get(f"/storyboards/{video_id}").text
    assert "还没保存的合并或拆分" in page and "放弃未保存的修改" in page
    assert len(re.findall(r'<article class="panel shot"', page)) == 3

    response = client.post(f"/storyboards/{video_id}/edit", data=form_for(draft, 1, "save"))
    assert response.headers["location"] == f"/storyboards/{video_id}?saved=2"
    assert store.load_draft(directory) is None
    v2 = current_doc(client, config, video_id)
    assert v2.shot_count == 3 and v2.shots[0].remake_note == "开头要有反差"
    assert current_doc(client, config, video_id, 1).shot_count == 4


def test_split_goes_to_draft_with_new_frames(client, video_id, config):
    doc = current_doc(client, config, video_id)
    directory = config.data_dir / "library/commerce/v_0001"

    response = client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "split:2", **{"s2.split_at": "2.0"}))
    assert response.status_code == 303

    draft = store.load_draft(directory)
    assert draft.shot_count == 5
    assert [(s.start, s.end) for s in draft.shots[1:3]] == [(doc.shots[1].start, 2.0), (2.0, doc.shots[1].end)]
    assert all(len(s.frames) == 3 for s in draft.shots)
    assert draft.shots[1].frames != draft.shots[2].frames


def test_discard_draft(client, video_id, config):
    doc = current_doc(client, config, video_id)
    directory = config.data_dir / "library/commerce/v_0001"
    client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "merge:1"))
    assert store.load_draft(directory) is not None

    response = client.post(f"/storyboards/{video_id}/edit", data={"action": "discard"})
    assert response.status_code == 303
    assert store.load_draft(directory) is None
    assert len(re.findall(r'<article class="panel shot"', client.get(f"/storyboards/{video_id}").text)) == 4


@pytest.mark.parametrize(
    ("action", "overrides", "message"),
    [
        ("split:2", {"s2.split_at": "1.0"}, "拆分点要在"),
        ("split:2", {}, "请先填拆分点"),
        ("merge:4", {}, "最后一个镜头"),
        ("save", {"s1.role": "intro"}, "取值不对"),
        ("save", {"shot_count": "9"}, "请刷新页面"),
    ],
)
def test_bad_edits_are_reported_and_change_nothing(client, video_id, config, action, overrides, message):
    doc = current_doc(client, config, video_id)
    response = client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, action, **overrides))
    assert response.status_code == 303
    page = client.get(response.headers["location"]).text
    assert 'role="alert"' in page and message in page

    with Session(client.app.state.engine) as session:
        assert len(session.exec(select(Storyboard)).all()) == 1
    assert store.load_draft(config.data_dir / "library/commerce/v_0001") is None


def test_saving_from_an_old_version_builds_on_that_version(client, video_id, config):
    doc = current_doc(client, config, video_id)
    client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "save", **{"s1.camera": "第二版的运镜"}))

    old_page = client.get(f"/storyboards/{video_id}?v=1").text
    assert "你在看第 1 版，最新的是第 2 版" in old_page and "第二版的运镜" not in old_page

    client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "save", **{"s1.audio": "第三版的声音"}))
    v3 = current_doc(client, config, video_id)
    assert v3.shots[0].audio == "第三版的声音"
    assert v3.shots[0].camera == doc.shots[0].camera  # 基于第 1 版，不带第 2 版的改动


# ── 导出与重新拆解 ──


def test_export_markdown_download(client, video_id, config):
    doc = current_doc(client, config, video_id)
    client.post(f"/storyboards/{video_id}/edit", data=form_for(doc, 1, "save", **{"s1.subject_action": "猫把水碗推下桌"}))

    latest = client.get(f"/storyboards/{video_id}/export.md")
    assert latest.status_code == 200
    assert latest.headers["content-type"].startswith("text/markdown")
    assert latest.headers["content-disposition"] == 'attachment; filename="storyboard-v_0001-v2.md"'
    assert latest.text.startswith("# 分镜脚本：猫咪饮水机（第 2 版）")
    assert "猫把水碗推下桌" in latest.text and "- 镜头数：4" in latest.text

    first = client.get(f"/storyboards/{video_id}/export.md?v=1")
    assert "猫把水碗推下桌" not in first.text and "（第 1 版）" in first.text


def test_rerun_queues_one_job_at_a_time(client, video_id, config):
    engine = client.app.state.engine
    assert client.post(f"/storyboards/{video_id}/rerun").status_code == 303
    client.post(f"/storyboards/{video_id}/rerun")  # 已经有一个在排队，不重复排
    with Session(engine) as session:
        assert len(session.exec(select(Job).where(Job.status == JOB_QUEUED)).all()) == 1

    page = client.get(f"/storyboards/{video_id}").text
    assert "排队中" in page and 'http-equiv="refresh"' in page  # 拆解期间页面自动刷新

    run_once(engine, config)
    page = client.get(f"/storyboards/{video_id}").text
    assert 'http-equiv="refresh"' not in page
    with Session(engine) as session:
        assert [v.version for v in store.list_versions(session, video_id)] == [1, 2]
