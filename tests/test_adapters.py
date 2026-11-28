"""五个适配层：配置选中假实现，假实现不联网也能走通接口。"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Literal

import pytest
import yaml
from pydantic import BaseModel

from app.config import load_config
from app.gen import ShotGenerator, get_generator
from app.llm import LLMClient, get_llm
from app.mail import Mailer, get_mailer
from app.sources import VideoSource, get_source
from app.tiktok import PostOptions, QuotaExceeded, RateLimited, TikTokClient, get_tiktok


def test_config_selects_fake_implementations(config):
    assert isinstance(get_llm(config), LLMClient)
    assert isinstance(get_source(config), VideoSource)
    assert isinstance(get_tiktok(config), TikTokClient)
    assert isinstance(get_generator(config), ShotGenerator)
    assert isinstance(get_mailer(config), Mailer)


def test_unimplemented_real_adapter_says_which_milestone(root):
    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"]["mail"] = "smtp"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    (root / ".env").write_text(
        "SMTP_HOST=smtp.example.com\nSMTP_PORT=587\nSMTP_USER=me\nSMTP_PASSWORD=not-a-real-password\n"
        "MAIL_FROM=me@example.com\nMAIL_POSTAL_ADDRESS=1 Example St\n",
        encoding="utf-8",
    )
    with pytest.raises(NotImplementedError, match="M5"):
        get_mailer(load_config(root=root))


# ── llm ──


class _Shot(BaseModel):
    index: int
    shot_size: Literal["特写", "中景", "全景"]
    subject_action: str
    product_visible: bool
    note: str | None
    confidence: float = 0.5


class _Board(BaseModel):
    hook_type: str
    shots: list[_Shot]
    first: _Shot


def test_fake_llm_returns_object_matching_schema(config, tmp_path):
    llm = get_llm(config)
    board = llm.complete_json(system="你是 mmu", prompt="拆一下", schema=_Board, images=[tmp_path / "a.jpg"])
    assert isinstance(board, _Board)
    assert board.first.shot_size == "特写"
    assert board.first.confidence == 0.5
    assert board.shots == []
    assert llm.calls[0].system == "你是 mmu"
    assert llm.calls[0].images == (tmp_path / "a.jpg",)


def test_fake_llm_responder_controls_output():
    from app.llm.fake import FakeLLM

    llm = FakeLLM(responder=lambda call: {"index": 2, "shot_size": "全景", "subject_action": "狗追球", "product_visible": True, "note": None})
    shot = llm.complete_json(system="", prompt="", schema=_Shot)
    assert (shot.index, shot.shot_size, shot.product_visible) == (2, "全景", True)


# ── sources ──


def test_fake_source_three_methods(config):
    source = get_source(config)
    by_plays = source.list_candidates(region="US", category="pets", days=7, ranking="plays")
    by_sales = source.list_candidates(region="US", category="pets", days=7, ranking="sales")

    assert [v.plays for v in by_plays] == sorted((v.plays for v in by_plays), reverse=True)
    assert all(v.linked_product for v in by_sales)
    cutoff = datetime.now(timezone.utc) - timedelta(days=7, minutes=1)
    assert all(v.posted_at >= cutoff for v in by_plays)
    assert "oldbutgold" not in {v.author_handle for v in by_plays}  # 12 天前发的

    one = source.get_video(by_plays[0].url)
    assert one.author_handle == by_plays[0].author_handle
    assert source.get_video("https://example.com/nope") is None

    assert source.get_creator("@goldenmax").is_affiliate is True
    assert source.get_creator("nobody") is None


# ── tiktok ──


def test_fake_tiktok_publish_flow(config, tmp_path):
    tiktok = get_tiktok(config)
    video = tmp_path / "final.mp4"

    first = tiktok.upload_to_inbox("my_account", video)
    assert first.status == "processing"
    assert tiktok.get_publish_status("my_account", first.remote_id).status == "inbox"

    info = tiktok.get_creator_info("my_account")
    assert "SELF_ONLY" in info.privacy_level_options and info.stitch_disabled
    post = tiktok.direct_post(
        "my_account", video, title="t", options=PostOptions(privacy_level="SELF_ONLY", is_aigc=True)
    )
    assert tiktok.posts[post.remote_id]["is_aigc"] is True
    assert tiktok.get_publish_status("my_account", post.remote_id).status == "published"
    assert tiktok.posts[post.remote_id]["is_aigc"] is True


def test_fake_tiktok_can_simulate_errors_and_quota(tmp_path):
    from app.tiktok.fake import FakeTikTok

    tiktok = FakeTikTok(invite_quota=1)
    tiktok.fail_next = RateLimited("too many requests")
    with pytest.raises(RateLimited):
        tiktok.upload_to_inbox("a", tmp_path / "x.mp4")
    assert tiktok.upload_to_inbox("a", tmp_path / "x.mp4").status == "processing"  # 只失败一次

    creator = tiktok.search_affiliate_creator("@goldenmax")
    assert creator is not None and tiktok.search_affiliate_creator("nobody") is None
    assert tiktok.get_invite_quota().remaining == 1
    tiktok.send_message(creator.creator_id, "hi")
    assert (tiktok.get_invite_quota().used, tiktok.get_invite_quota().remaining) == (1, 0)
    with pytest.raises(QuotaExceeded):
        tiktok.send_message(creator.creator_id, "again")


# ── mail ──


def test_fake_mailer_send_and_replies(config):
    mailer = get_mailer(config)
    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    message_id = mailer.send("collab@catmomlily.example.com", "Paid UGC collab", "Hi Lily")
    assert mailer.sent[0]["to"] == "collab@catmomlily.example.com"
    assert mailer.fetch_replies(before) == []

    mailer.add_reply(message_id, "Sounds good!")
    (reply,) = mailer.fetch_replies(before)
    assert reply.in_reply_to == message_id
    assert reply.from_addr == "collab@catmomlily.example.com"
    assert mailer.fetch_replies(datetime.now(timezone.utc) + timedelta(minutes=1)) == []


# ── gen ──


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
def test_fake_generator_makes_a_real_vertical_clip(config, tmp_path):
    generator = get_generator(config)
    out = generator.generate("sunlit living room, no product", 1.5, tmp_path / "gen" / "shot.mp4")
    assert out.is_file()

    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,width,height:format=duration", "-of", "json", str(out)],
        check=True, capture_output=True, text=True,
    )  # fmt: skip
    info = json.loads(probe.stdout)
    video = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (1080, 1920)
    assert any(s["codec_type"] == "audio" for s in info["streams"])
    assert abs(float(info["format"]["duration"]) - 1.5) < 0.1
    assert generator.prompts == ["sunlit living room, no product"]
