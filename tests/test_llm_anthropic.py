"""模型适配层的真实现。不联网：用真的 Anthropic SDK，但把 HTTP 层换成本地假的，核对请求和解析。"""

from __future__ import annotations

import base64
import json
from typing import Literal

import anthropic
import httpx2
import pytest
import yaml
from pydantic import BaseModel

from app.config import load_config
from app.llm import LLMError, get_llm
from app.llm.anthropic_client import AnthropicLLM


class Verdict(BaseModel):
    label: Literal["viral", "commerce"]
    score: int
    reason: str


def _message(text: str, stop_reason: str = "end_turn") -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 10},
    }


def make_llm(*responses):
    """responses: 依次返回的 (状态码, 响应体)。返回 (llm, 收到的请求体列表)。"""
    queue = list(responses)
    requests: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append({"headers": request.headers, "body": json.loads(request.content)})
        status, body = queue.pop(0)
        return httpx2.Response(status, json=body)

    client = anthropic.Anthropic(
        api_key="sk-test-not-a-real-key",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicLLM(api_key="unused", default_model="claude-sonnet-5-5", client=client), requests


GOOD = json.dumps({"label": "commerce", "score": 82, "reason": "开头两秒就有反差"}, ensure_ascii=False)


def test_request_shape_and_parsed_result(tmp_path):
    frame = tmp_path / "f_0000100.jpg"
    frame.write_bytes(b"\xff\xd8fake-jpeg-bytes")
    llm, requests = make_llm((200, _message(GOOD)))

    verdict = llm.complete_json(system="你是 mmu", prompt="给这条视频打分", schema=Verdict, images=[frame])

    assert verdict == Verdict(label="commerce", score=82, reason="开头两秒就有反差")
    (request,) = requests
    body = request["body"]
    assert body["model"] == "claude-sonnet-5-5"
    assert body["system"] == "你是 mmu"
    assert body["max_tokens"] >= 4000
    # 图片在前、文字在后，图片按 base64 发送
    image, text = body["messages"][0]["content"]
    assert image["source"] == {
        "type": "base64",
        "media_type": "image/jpeg",
        "data": base64.standard_b64encode(b"\xff\xd8fake-jpeg-bytes").decode(),
    }
    assert text == {"type": "text", "text": "给这条视频打分"}
    # 要求按 JSON 结构返回
    schema = body["output_config"]["format"]
    assert schema["type"] == "json_schema"
    assert set(schema["schema"]["properties"]) == {"label", "score", "reason"}
    # 这一代模型不接受的参数没有被发出去
    assert not {"temperature", "top_p", "top_k", "tool_choice"} & set(body)
    assert body.get("thinking", {}).get("type") != "disabled"
    # 用的是传进去的密钥（这版 SDK 把它放在 Authorization 头里），不是环境里别的凭据
    assert request["headers"]["authorization"] == "Bearer sk-test-not-a-real-key"


def test_model_can_be_overridden_per_call():
    llm, requests = make_llm((200, _message(GOOD)))
    llm.complete_json(system="s", prompt="p", schema=Verdict, model="claude-haiku-5-5")
    assert requests[0]["body"]["model"] == "claude-haiku-5-5"


def test_invalid_output_is_retried_once_then_succeeds():
    bad = json.dumps({"label": "boring", "score": "high"})
    llm, requests = make_llm((200, _message(bad)), (200, _message(GOOD)))
    assert llm.complete_json(system="s", prompt="p", schema=Verdict).score == 82
    assert len(requests) == 2


def test_two_invalid_outputs_raise():
    llm, requests = make_llm((200, _message("not json")), (200, _message("still not json")))
    with pytest.raises(LLMError, match="两次"):
        llm.complete_json(system="s", prompt="p", schema=Verdict)
    assert len(requests) == 2


def test_truncated_output_is_retried():
    llm, requests = make_llm((200, _message(GOOD[:20], stop_reason="max_tokens")), (200, _message(GOOD)))
    assert llm.complete_json(system="s", prompt="p", schema=Verdict).label == "commerce"
    assert len(requests) == 2


def test_refusal_is_not_retried():
    llm, requests = make_llm((200, _message("", stop_reason="refusal")))
    with pytest.raises(LLMError, match="拒绝"):
        llm.complete_json(system="s", prompt="p", schema=Verdict)
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("status", "error_type", "expected"),
    [
        (401, "authentication_error", "ANTHROPIC_API_KEY"),
        (404, "not_found_error", "llm.model"),
        (429, "rate_limit_error", "限流"),
        (529, "overloaded_error", "HTTP 529"),
    ],
)
def test_api_errors_become_readable_messages(status, error_type, expected):
    body = {"type": "error", "error": {"type": error_type, "message": "nope"}}
    llm, requests = make_llm((status, body))
    with pytest.raises(LLMError, match=expected) as exc:
        llm.complete_json(system="s", prompt="p", schema=Verdict)
    assert len(requests) == 1  # 这一层不重试接口错误
    assert "sk-test" not in str(exc.value)


def test_unsupported_image_type_is_rejected(tmp_path):
    llm, requests = make_llm()
    with pytest.raises(LLMError, match="图片格式"):
        llm.complete_json(system="s", prompt="p", schema=Verdict, images=[tmp_path / "clip.gif"])
    assert requests == []


def test_config_selects_real_client_with_key_from_env_file(root):
    path = root / "config/settings.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["adapters"]["llm"] = "anthropic"
    data["llm"]["model"] = "claude-sonnet-5-5"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    (root / ".env").write_text("ANTHROPIC_API_KEY=sk-test-not-a-real-key\n", encoding="utf-8")

    llm = get_llm(load_config(root=root))

    assert isinstance(llm, AnthropicLLM)
    assert llm._default_model == "claude-sonnet-5-5"
    assert llm._client.api_key == "sk-test-not-a-real-key"
