from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from app.config import ConfigError, load_config


def _edit_yaml(path: Path, mutate) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_loads_shipped_config(config, root):
    s = config.settings
    assert s.download.mode == "manual"
    assert s.llm.model == "claude-sonnet-5-5"
    assert (s.storyboard.scene_threshold, s.storyboard.min_shot_sec) == (27, 0.3)
    assert (s.storyboard.whisper_model, s.storyboard.whisper_device) == ("small", "cpu")
    assert s.remake.ai_max_ratio == 0.2
    assert s.remake.gap_max_ratio == 0.3
    assert (s.remake.frame_similarity_max, s.remake.copy_overlap_max) == (0.85, 0.3)
    assert (s.remake.loudness_lufs, s.remake.duration_min_sec, s.remake.duration_max_sec) == (-14, 5, 90)
    assert s.remake.safe_margin.model_dump() == {"top": 160, "bottom": 480, "left": 60, "right": 160}
    assert s.publish.daily_limit == 2
    assert s.outreach.cooldown_days == 14
    assert set(s.adapters.model_dump().values()) == {"fake"}

    p = config.persona
    assert (p.name, p.timezone, p.run_at) == ("mmu", "America/Los_Angeles", "22:30")
    assert p.min_score == 70 and p.daily_favorites_max == 30
    assert list(p.taste) == ["hook", "pet_moment", "clarity", "commerce_fit", "remakeable"]

    assert len(config.qc_rules.rules) == 7
    assert config.data_dir == root / "data"
    assert config.db_path == root / "data" / "app.db"


def test_missing_setting_is_named(root):
    _edit_yaml(root / "config/settings.yaml", lambda d: d["publish"].pop("daily_limit"))
    with pytest.raises(ConfigError) as exc:
        load_config(root=root)
    assert "config/settings.yaml" in str(exc.value)
    assert "缺少 publish.daily_limit" in str(exc.value)


def test_several_problems_reported_together(root):
    def mutate(d):
        d.pop("remake")
        d["download"]["mode"] = "torrent"
        d["adapters"]["lmm"] = "fake"  # 拼错的项

    _edit_yaml(root / "config/settings.yaml", mutate)
    with pytest.raises(ConfigError) as exc:
        load_config(root=root)
    message = str(exc.value)
    assert "缺少 remake" in message
    assert "download.mode" in message
    assert "adapters.lmm" in message


def test_missing_persona_field_is_named(root):
    _edit_yaml(root / "personas/mmu.yaml", lambda d: d["thresholds"].pop("viral_min_plays"))
    with pytest.raises(ConfigError) as exc:
        load_config(root=root)
    assert "personas/mmu.yaml" in str(exc.value)
    assert "缺少 thresholds.viral_min_plays" in str(exc.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [("timezone", "America/Los_Angles"), ("run_at", "25:00"), ("run_at", 1350)],
)
def test_bad_persona_values_rejected(root, field, value):
    _edit_yaml(root / "personas/mmu.yaml", lambda d: d.update({field: value}))
    with pytest.raises(ConfigError) as exc:
        load_config(root=root)
    assert field in str(exc.value)


def test_missing_file_is_named(root):
    (root / "config/qc_rules.yaml").unlink()
    with pytest.raises(ConfigError, match="config/qc_rules.yaml"):
        load_config(root=root)


def test_real_adapter_requires_its_secret(root):
    _edit_yaml(root / "config/settings.yaml", lambda d: d["adapters"].update({"llm": "anthropic"}))
    with pytest.raises(ConfigError) as exc:
        load_config(root=root)
    assert "ANTHROPIC_API_KEY" in str(exc.value)

    # 留空的占位等同于没填
    (root / ".env").write_text("ANTHROPIC_API_KEY=\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="ANTHROPIC_API_KEY"):
        load_config(root=root)


def test_secret_read_from_env_file_and_never_printed(root):
    _edit_yaml(root / "config/settings.yaml", lambda d: d["adapters"].update({"llm": "anthropic"}))
    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-test-not-a-real-key\n", encoding="utf-8")
    config = load_config(root=root)
    assert config.secrets.anthropic_api_key.get_secret_value() == "sk-test-not-a-real-key"
    assert "sk-test-not-a-real-key" not in repr(config)
    assert "sk-test-not-a-real-key" not in str(config.secrets)


def test_env_example_lists_every_secret():
    from app.config import PROJECT_ROOT, Secrets

    example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    listed = {line.split("=")[0] for line in example.splitlines() if "=" in line and not line.startswith("#")}
    assert listed == {name.upper() for name in Secrets.model_fields}
