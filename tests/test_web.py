from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.db.models import Job
from app.web.main import create_app
from app.worker import run_once

SIX_PAGES = {
    "/favorites": "收藏夹",
    "/storyboards": "分镜",
    "/remake": "翻拍工作台",
    "/publish": "发布队列",
    "/creators": "达人库",
    "/settings": "设置",
}


@pytest.fixture
def client(config):
    app = create_app(config)
    with TestClient(app) as client:
        yield client
    app.state.engine.dispose()


def _count(html: str, status: str) -> int:
    return int(re.search(rf'data-status="{status}">(\d+)<', html).group(1))


@pytest.mark.parametrize(("path", "name"), SIX_PAGES.items())
def test_six_pages_return_200(client, path, name):
    response = client.get(path)
    assert response.status_code == 200
    assert f"<h1>{name}</h1>" in response.text


def test_nav_links_to_all_six_pages(client):
    html = client.get("/").text
    for path, name in SIX_PAGES.items():
        assert f'<a href="{path}"' in html
        assert name in html


def test_home_shows_job_counts_by_status(client):
    html = client.get("/").text
    for label in ("排队中", "进行中", "已完成", "失败"):
        assert label in html
    assert [_count(html, s) for s in ("queued", "running", "done", "failed")] == [0, 0, 0, 0]


def test_echo_button_enqueues_and_counts_follow_the_worker(client, config):
    response = client.post("/jobs/echo")
    assert response.status_code == 200
    assert _count(response.text, "queued") == 1

    engine = client.app.state.engine
    with Session(engine) as session:
        job = session.exec(select(Job)).one()
        assert job.type == "echo"

    run_once(engine, config)

    html = client.get("/partials/jobs").text
    assert _count(html, "queued") == 0
    assert _count(html, "done") == 1
    assert _count(client.get("/").text, "done") == 1


def test_static_assets_served_locally(client):
    assert client.get("/static/htmx.min.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200
    assert "unpkg" not in client.get("/").text  # 不依赖外网 CDN


def test_settings_shows_whether_secrets_are_set_but_never_values(root):
    from app.config import load_config

    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-test-not-a-real-key\n", encoding="utf-8")
    app = create_app(load_config(root=root))
    with TestClient(app) as client:
        html = client.get("/settings").text
    app.state.engine.dispose()
    assert "ANTHROPIC_API_KEY" in html
    assert "已填" in html
    assert "sk-test-not-a-real-key" not in html


def test_startup_creates_data_dirs(client, config):
    for sub in ("inbox", "library/viral", "library/commerce", "projects", "outbox"):
        assert (config.data_dir / sub).is_dir()
