from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, AppConfig, load_config
from app.db import init_db, make_engine


@pytest.fixture(autouse=True)
def _no_real_secrets(monkeypatch):
    """测试不读这台电脑上的真实密钥。"""
    from app.config import Secrets

    for name in Secrets.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.delenv("TK_ROOT", raising=False)
    monkeypatch.delenv("TK_DATA_DIR", raising=False)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """一份可以随便改的工程配置副本（config/、personas/），没有 .env。"""
    shutil.copytree(PROJECT_ROOT / "config", tmp_path / "config")
    shutil.copytree(PROJECT_ROOT / "personas", tmp_path / "personas")
    return tmp_path


@pytest.fixture
def config(root: Path) -> AppConfig:
    return load_config(root=root)


@pytest.fixture
def engine(config: AppConfig):
    engine = make_engine(config.db_path)
    init_db(engine)
    yield engine
    engine.dispose()
