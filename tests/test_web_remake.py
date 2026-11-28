"""M2 的操作台部分：建项目、传素材和录音、出片、审片页、通过与打回、改文案、补拍清单。"""

from __future__ import annotations

import subprocess

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db.models import (
    JOB_DONE,
    JOB_QUEUED,
    PROJECT_APPROVED,
    PROJECT_REJECTED,
    PROJECT_REVIEW,
    AssetSegment,
    Job,
    Project,
    PublishJob,
    Render,
    Storyboard,
)
from app.remake import render, store
from app.web.main import create_app
from app.worker import run_once
from tests.fixtures.make_video import make_test_video

REFERENCE = [("red", 2.0), ("pattern", 2.0), ("blue", 2.0), ("bars", 2.0)]
FOOTAGE = [("cat.mp4", "gradients"), ("bowl.mp4", "rgb"), ("fountain.mp4", "yuv"), ("sofa.mp4", "gradients2")]


@pytest.fixture(autouse=True)
def _fast_encode(monkeypatch):
    monkeypatch.setattr(render, "X264_PRESET", "ultrafast")
    monkeypatch.setattr(render, "CLIP_PRESET", "ultrafast")


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app, follow_redirects=False) as client:
        yield client
    app.state.engine.dispose()


def run_jobs(client, config) -> None:
    while run_once(client.app.state.engine, config):
        pass


@pytest.fixture
def storyboard_id(client, tmp_path, config) -> int:
    path = tmp_path / "reference.mp4"
    make_test_video(path, REFERENCE, size=(360, 640), audio=None)
    with path.open("rb") as handle:
        response = client.post(
            "/storyboards/import", files={"file": ("reference.mp4", handle, "video/mp4")}, data={"label": "commerce"}
        )
    assert response.status_code == 303
    run_jobs(client, config)
    with Session(client.app.state.engine) as session:
        return session.exec(select(Storyboard)).one().id


def create_project(client, storyboard_id: int) -> int:
    response = client.post(
        "/remake",
        data={"storyboard_id": storyboard_id, "product_name": "Cat Fountain", "point1": "quiet pump",
              "point2": "easy to clean", "point3": "2L tank"},
    )  # fmt: skip
    assert response.status_code == 303
    return int(response.headers["location"].rsplit("/", 1)[1])


def upload_footage(client, tmp_path, project_id: int, footage=FOOTAGE, seconds=3.0):
    files = []
    for name, scene in footage:
        path = tmp_path / name
        make_test_video(path, [(scene, seconds)], size=(360, 640))
        files.append(("files", (name, path.read_bytes(), "video/mp4")))
    return client.post(f"/remake/{project_id}/assets", files=files)


@pytest.fixture
def project_id(client, tmp_path, config, storyboard_id) -> int:
    """一个素材已入库的项目。"""
    project_id = create_project(client, storyboard_id)
    assert upload_footage(client, tmp_path, project_id).status_code == 303
    run_jobs(client, config)
    return project_id


@pytest.fixture
def rendered(client, config, project_id) -> int:
    """出过一版成片的项目。"""
    assert client.post(f"/remake/{project_id}/run").status_code == 303
    run_jobs(client, config)
    return project_id


def queued(client, job_type: str) -> list[Job]:
    with Session(client.app.state.engine) as session:
        return list(session.exec(select(Job).where(Job.type == job_type, Job.status == JOB_QUEUED)).all())


# ── 建项目 ──


def test_storyboard_page_links_to_new_project(client, storyboard_id):
    page = client.get("/storyboards/1").text
    assert f'href="/remake/new?storyboard_id={storyboard_id}"' in page and "用它翻拍" in page

    form = client.get(f"/remake/new?storyboard_id={storyboard_id}")
    assert form.status_code == 200 and "4 个镜头" in form.text and 'name="point3"' in form.text
    assert client.get("/remake/new?storyboard_id=999").status_code == 404


def test_create_project_needs_name_and_three_points(client, storyboard_id, config):
    bad = client.post("/remake", data={"storyboard_id": storyboard_id, "product_name": "Cat Fountain", "point1": "quiet"})
    assert bad.status_code == 400 and "三条卖点都要填" in bad.text and 'value="quiet"' in bad.text

    project_id = create_project(client, storyboard_id)
    with Session(client.app.state.engine) as session:
        project = session.get(Project, project_id)
        assert (project.product_name, project.selling_points, project.status) == (
            "Cat Fountain", ["quiet pump", "easy to clean", "2L tank"], "draft",
        )  # fmt: skip
    assert (store.project_dir(config, project_id) / "assets").is_dir()

    page = client.get(f"/remake/{project_id}")
    assert page.status_code == 200 and "还没有素材" in page.text and "待出片" in page.text
    assert "4. 审片" not in page.text
    listing = client.get("/remake").text
    assert "Cat Fountain" in listing and "p_0001" in listing
    assert client.get("/remake/999").status_code == 404


# ── 素材与录音 ──


def test_upload_assets_queues_ingest_and_shows_segments(client, tmp_path, config, storyboard_id):
    project_id = create_project(client, storyboard_id)
    response = upload_footage(client, tmp_path, project_id, FOOTAGE[:2])
    assert response.status_code == 303
    assert sorted(job.payload["asset"] for job in queued(client, "asset_ingest")) == ["bowl.mp4", "cat.mp4"]

    page = client.get(f"/remake/{project_id}")
    assert "排队中" in page.text and "data-autorefresh" in page.text  # 入库期间页面自动刷新
    assert client.post(f"/remake/{project_id}/run").headers["location"].startswith(f"/remake/{project_id}?error=")
    assert queued(client, "remake") == []  # 素材还在入库，不能出片

    run_jobs(client, config)
    page = client.get(f"/remake/{project_id}")
    assert "data-autorefresh" not in page.text
    assert "2 个文件，2 个片段" in page.text and "/media/projects/p_0001/frames/cat.mp4/" in page.text
    frame = page.text.split('/media/projects/p_0001/frames/cat.mp4/')[1].split('"')[0]
    assert client.get(f"/media/projects/p_0001/frames/cat.mp4/{frame}").status_code == 200


def test_upload_rejects_non_videos_and_renames_duplicates(client, tmp_path, config, storyboard_id):
    project_id = create_project(client, storyboard_id)
    response = client.post(
        f"/remake/{project_id}/assets",
        files=[("files", ("notes.txt", b"hello", "text/plain")), ("files", ("broken.mp4", b"not a video", "video/mp4"))],
    )
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert store.list_assets(store.project_dir(config, project_id)) == [] and queued(client, "asset_ingest") == []

    upload_footage(client, tmp_path, project_id, [("../../evil name!.mp4", "rgb")])
    upload_footage(client, tmp_path, project_id, [("evil_name.mp4", "yuv")])
    names = [path.name for path in store.list_assets(store.project_dir(config, project_id))]
    assert names == ["evil_name.mp4", "evil_name_2.mp4"]


def test_delete_asset_removes_files_and_segments(client, config, project_id):
    directory = store.project_dir(config, project_id)
    response = client.post(f"/remake/{project_id}/assets/delete", data={"asset": "cat.mp4"})
    assert response.status_code == 303
    assert "cat.mp4" not in [path.name for path in store.list_assets(directory)]
    assert not store.proxy_path(directory, "cat.mp4").exists()
    assert not store.asset_frames_dir(directory, "cat.mp4").exists()
    with Session(client.app.state.engine) as session:
        paths = {s.path for s in session.exec(select(AssetSegment).where(AssetSegment.project_id == project_id))}
    assert paths == {"assets/bowl.mp4", "assets/fountain.mp4", "assets/sofa.mp4"}


def test_voiceover_upload_replace_and_delete(client, tmp_path, config, project_id):
    directory = store.project_dir(config, project_id)
    bad = client.post(f"/remake/{project_id}/voiceover", files={"file": ("take.txt", b"x", "text/plain")})
    assert "error=" in bad.headers["location"] and store.current_voiceover(directory) is None
    broken = client.post(f"/remake/{project_id}/voiceover", files={"file": ("take.wav", b"not audio", "audio/wav")})
    assert "error=" in broken.headers["location"] and store.current_voiceover(directory) is None

    wav = tmp_path / "take1.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-t", "3", "-i", "sine=frequency=220", str(wav)], check=True
    )
    ok = client.post(f"/remake/{project_id}/voiceover", files={"file": ("take1.wav", wav.read_bytes(), "audio/wav")})
    assert ok.status_code == 303 and store.current_voiceover(directory) == "vo/take1.wav"
    assert "take1.wav" in client.get(f"/remake/{project_id}").text

    client.post(f"/remake/{project_id}/voiceover/delete")
    assert store.current_voiceover(directory) is None


# ── 出片与审片 ──


def test_run_renders_and_review_page_shows_everything(client, config, rendered):
    project_id = rendered
    with Session(client.app.state.engine) as session:
        row = session.exec(select(Render).where(Render.project_id == project_id)).one()
        assert session.get(Project, project_id).status == PROJECT_REVIEW
    page = client.get(f"/remake/{project_id}")
    text = page.text

    assert page.status_code == 200 and "第 1 版成片" in text and "待审" in text
    assert f'src="/media/projects/p_0001/{row.path}"' in text
    assert client.get(f"/media/projects/p_0001/{row.path}").status_code == 200
    # 并排：每个镜头一行，左边参考分镜的关键帧，右边用的素材
    assert text.count("/media/library/commerce/v_0001/frames/") == 4
    assert text.count("规则配的") == 4 and "cat.mp4" in text
    # 质检三组
    for heading in ("技术项", "差异化项", "规则项", "格式与分辨率", "画面与参考视频的相似度", "真实场景拍摄"):
        assert heading in text
    assert "通过，生成发布任务" in text and "打回，带着意见重新规划" in text
    assert "含 AI 生成的镜头" not in text and "补拍清单" not in text
    assert client.get(f"/remake/{project_id}?r=7").status_code == 404
    assert "<td>1 版</td>" in client.get("/remake").text


def test_run_is_refused_without_assets_or_while_running(client, config, storyboard_id, tmp_path):
    project_id = create_project(client, storyboard_id)
    assert "error=" in client.post(f"/remake/{project_id}/run").headers["location"]
    assert queued(client, "remake") == []

    upload_footage(client, tmp_path, project_id)
    run_jobs(client, config)
    client.post(f"/remake/{project_id}/run")
    client.post(f"/remake/{project_id}/run")  # 连点两次只排一个任务
    assert len(queued(client, "remake")) == 1
    assert "出片" in client.get(f"/remake/{project_id}").text


def test_approve_creates_one_publish_job(client, config, rendered):
    project_id = rendered
    # 假模型下规则项都是“需要人工确认”，没有不通过的项，可以直接通过
    response = client.post(f"/remake/{project_id}/renders/1/approve")
    assert response.status_code == 303 and "notice=" in response.headers["location"]
    client.post(f"/remake/{project_id}/renders/1/approve")  # 重复点不会多生成

    with Session(client.app.state.engine) as session:
        row = session.exec(select(Render).where(Render.project_id == project_id)).one()
        publish = session.exec(select(PublishJob)).all()
        assert row.approved is True and session.get(Project, project_id).status == PROJECT_APPROVED
        (job,) = publish
        assert (job.render_id, job.level, job.status, job.confirmed_at) == (row.id, "L0", "pending", None)
        # 通过时就排好了发布时刻、备好了发布内容；真正往外发还要在发布队列里确认
        assert job.scheduled_at is not None and job.details["video"] == "projects/p_0001/renders/render_v1.mp4"
        assert job.details["product_name"] == "Cat Fountain"
    text = client.get(f"/remake/{project_id}").text
    assert "这一版已通过" in text and "通过，生成发布任务" not in text
    # 通过之后不能再打回
    rejected = client.post(f"/remake/{project_id}/renders/1/reject", data={"feedback": "换一段"})
    assert "error=" in rejected.headers["location"] and queued(client, "remake") == []


def _set_report(client, project_id: int, **update) -> None:
    with Session(client.app.state.engine) as session:
        row = session.exec(select(Render).where(Render.project_id == project_id)).one()
        row.qc_report = {**row.qc_report, **update}
        session.add(row)
        session.commit()


def test_approve_is_blocked_when_differentiation_fails(client, config, rendered):
    project_id = rendered
    _set_report(client, project_id, passed=False, blocking=True)

    text = client.get(f"/remake/{project_id}").text
    assert "只能打回重做" in text and "通过，生成发布任务" not in text
    response = client.post(f"/remake/{project_id}/renders/1/approve", data={"override": "1"})
    assert "error=" in response.headers["location"]
    with Session(client.app.state.engine) as session:
        assert session.exec(select(Render)).one().approved is None
        assert session.exec(select(PublishJob)).all() == []


def test_approve_with_failed_checks_needs_explicit_override(client, config, rendered):
    project_id = rendered
    _set_report(client, project_id, passed=False, blocking=False)

    assert "我已看过没通过的项" in client.get(f"/remake/{project_id}").text
    assert "error=" in client.post(f"/remake/{project_id}/renders/1/approve").headers["location"]
    with Session(client.app.state.engine) as session:
        assert session.exec(select(PublishJob)).all() == []
    assert "notice=" in client.post(f"/remake/{project_id}/renders/1/approve", data={"override": "1"}).headers["location"]
    with Session(client.app.state.engine) as session:
        assert len(session.exec(select(PublishJob)).all()) == 1


def test_reject_needs_feedback_and_replans_with_it(client, config, rendered):
    project_id = rendered
    empty = client.post(f"/remake/{project_id}/renders/1/reject", data={"feedback": "  "})
    assert "error=" in empty.headers["location"] and queued(client, "remake") == []

    response = client.post(
        f"/remake/{project_id}/renders/1/reject", data={"feedback": "第 2 个镜头换一段猫正脸的", "rewrite_copy": "1"}
    )
    assert response.status_code == 303
    (job,) = queued(client, "remake")
    assert job.payload == {"project_id": project_id, "feedback": "第 2 个镜头换一段猫正脸的", "rewrite_copy": True}
    with Session(client.app.state.engine) as session:
        row = session.exec(select(Render)).one()
        assert (row.approved, row.feedback) == (False, "第 2 个镜头换一段猫正脸的")
        assert session.get(Project, project_id).status == PROJECT_REJECTED
        assert session.exec(select(PublishJob)).all() == []

    run_jobs(client, config)
    with Session(client.app.state.engine) as session:
        versions = [(r.version, r.approved) for r in session.exec(select(Render).order_by(Render.version))]
        assert versions == [(1, False), (2, None)]
        assert session.get(Project, project_id).status == PROJECT_REVIEW
        assert session.get(Job, job.id).status == JOB_DONE
    plan = store.load_plan(store.project_dir(config, project_id))
    assert plan.feedback == "第 2 个镜头换一段猫正脸的"

    text = client.get(f"/remake/{project_id}").text
    assert "第 2 版成片" in text and "带着打回意见重新规划的" in text
    old = client.get(f"/remake/{project_id}?r=1").text
    assert "这一版被打回了" in old and "通过，生成发布任务" not in old


def test_rerun_after_a_failed_redo_still_carries_the_feedback(client, config, rendered):
    project_id = rendered
    client.post(f"/remake/{project_id}/renders/1/reject", data={"feedback": "开头换成猫的特写"})
    with Session(client.app.state.engine) as session:  # 假装打回后的重做任务失败了
        (job,) = session.exec(select(Job).where(Job.type == "remake", Job.status == JOB_QUEUED)).all()
        job.status, job.error = "failed", "VideoError: 导出成片失败"
        session.add(job)
        session.commit()

    text = client.get(f"/remake/{project_id}").text
    assert "出片失败" in text and "导出成片失败" in text and "重新出片" in text
    client.post(f"/remake/{project_id}/run")
    (retry,) = queued(client, "remake")
    assert retry.payload["feedback"] == "开头换成猫的特写"


def test_static_urls_change_when_the_files_change(client):
    page = client.get("/remake").text
    assert '/static/app.css?v=' in page and '/static/htmx.min.js?v=' in page
    version = page.split("/static/app.css?v=")[1].split('"')[0]
    assert version.isdigit() and client.get(f"/static/app.css?v={version}").status_code == 200


def test_copy_can_be_edited_and_is_burned_into_the_next_render(client, config, rendered):
    project_id = rendered
    directory = store.project_dir(config, project_id)
    assert "5. 文案" in client.get(f"/remake/{project_id}").text

    response = client.post(
        f"/remake/{project_id}/copy",
        data={"title": " My picky cat finally drinks ", "hashtags": "#catsoftiktok, petfountain catsoftiktok",
              "s1.voiceover": "Does your cat ignore her bowl?", "s1.subtitle": "She ignores her bowl",
              "s3.subtitle": "So I tried this"},
    )  # fmt: skip
    assert response.status_code == 303
    saved = store.load_copy(directory)
    assert (saved.title, saved.hashtags, saved.edited_by_user) == (
        "My picky cat finally drinks", ["catsoftiktok", "petfountain"], True,
    )  # fmt: skip
    assert [(line.shot, line.subtitle) for line in saved.lines] == [(1, "She ignores her bowl"), (3, "So I tried this")]

    client.post(f"/remake/{project_id}/run")
    run_jobs(client, config)
    plan = store.load_plan(directory, "renders/render_v2.plan.json")
    assert {item.shot: item.text for item in plan.timeline if item.text} == {1: "She ignores her bowl", 3: "So I tried this"}
    assert store.load_copy(directory).edited_by_user is True  # 没勾“重写文案”，沿用我改的
    text = client.get(f"/remake/{project_id}").text
    assert "She ignores her bowl" in text and "2 条字幕都在安全区内" in text


def test_blocked_run_shows_reasons_and_reshoot_list(client, tmp_path, config, storyboard_id):
    project_id = create_project(client, storyboard_id)
    upload_footage(client, tmp_path, project_id, FOOTAGE[:2], seconds=2.2)  # 4 个镜头只配得上 2 个
    run_jobs(client, config)
    client.post(f"/remake/{project_id}/run")
    run_jobs(client, config)

    text = client.get(f"/remake/{project_id}").text
    assert "先补拍" in text and "这一次没有出片" in text and "4 个镜头里有 2 个没有合适的素材" in text
    assert "当前规划（没有出片）" in text and text.count("待补拍") == 2 and "没有成片" in text
    assert "通过，生成发布任务" not in text

    export = client.get(f"/remake/{project_id}/reshoot.md")
    assert export.status_code == 200 and "reshoot-p_0001.md" in export.headers["content-disposition"]
    assert export.text.count("## 镜头") == 2 and "# 补拍清单：Cat Fountain（p_0001）" in export.text
