from __future__ import annotations

import httpx
import pytest

from deal_finder.ai.client import AiUnavailable, OllamaClient

MESSAGES = [
    {"role": "system", "content": "rules"},
    {"role": "user", "content": [
        {"type": "text", "text": "listing"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
    ]},
]


def _server(monkeypatch, *responses):
    sent, queue = [], list(responses)

    def post(url, json, timeout):
        sent.append((url, json))
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    monkeypatch.setattr("deal_finder.ai.client.httpx.post", post)
    return sent


def test_asks_ollama_for_the_whole_prompt(monkeypatch):
    sent = _server(monkeypatch, (200, {"message": {"content": "PASS"}}))
    client = OllamaClient("http://x:1/v1", "m", context_tokens=9000)
    assert client.chat(MESSAGES, reasoning_effort="none") == "PASS"
    url, body = sent[0]
    assert url == "http://x:1/api/chat"
    assert body["options"]["num_ctx"] == 9000 and body["truncate"] is False and body["think"] is False
    assert body["messages"][1] == {"role": "user", "content": "listing", "images": ["QUJD"]}


def test_other_servers_get_the_openai_request(monkeypatch):
    sent = _server(monkeypatch, (404, {"detail": "Not Found"}), (200, {"choices": [{"message": {"content": "PASS"}}]}))
    assert OllamaClient("http://x:1/v1", "m").chat(MESSAGES) == "PASS"
    assert sent[1][0] == "http://x:1/v1/chat/completions" and sent[1][1]["messages"] == MESSAGES


@pytest.mark.parametrize("status, error", [(404, "model 'm' not found"), (400, "request exceeds the available context size")])
def test_ollama_errors_are_raised(monkeypatch, status, error):
    sent = _server(monkeypatch, (status, {"error": error}))
    with pytest.raises(AiUnavailable, match=error.split()[-1]):
        OllamaClient("http://x:1/v1", "m").chat(MESSAGES)
    assert len(sent) == 1
