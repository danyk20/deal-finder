"""Thin synchronous client for a local Ollama server, over plain HTTP (httpx).

Ollama is asked through its own API (``/api/chat``), because only that one lets a request
set the context size and forbid cutting the prompt. Through the OpenAI-compatible one, a
listing's text plus 3 photos over Ollama's default 4096 tokens silently lost ALL of the
text, and the model judged the photos alone (live, Ollama 0.40.22, gemma4:12b).

Any other OpenAI-compatible server (llama.cpp ``llama-server``, LM Studio) still works by
pointing ``base_url`` at it: without an ``/api/chat`` there, ``{base_url}/chat/completions``
is used. Its context size is set on that server.
"""

from __future__ import annotations

import httpx


CONTEXT_TOKENS = 8192  # default; see Settings.ollama_context_tokens


class AiUnavailable(Exception):
    """Raised when the local model server can't be reached or returns an error."""


class OllamaClient:
    def __init__(self, base_url: str, model: str, timeout: float = 120.0,
                 context_tokens: int = CONTEXT_TOKENS) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.context_tokens = context_tokens

    def available(self) -> bool:
        try:
            resp = httpx.get(f"{self.base_url}/models", timeout=5.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        json_mode: bool = False,
        reasoning_effort: str | None = None,
    ) -> str:
        """``reasoning_effort="none"`` switches off a thinking model's hidden reasoning
        (e.g. gemma4: ~1s instead of ~100s and ~1000 reasoning tokens for a one-number
        answer). Only sent when given; servers that don't know it ignore it."""
        options: dict = {"temperature": temperature, "num_ctx": self.context_tokens}
        if max_tokens is not None:
            options["num_predict"] = max_tokens
        body: dict = {
            "model": self.model,
            "messages": [_native_message(m) for m in messages],
            "stream": False,
            "truncate": False,  # an error, rather than an answer about half a listing
            "options": options,
        }
        if json_mode:
            body["format"] = "json"
        if reasoning_effort is not None:
            body["think"] = False if reasoning_effort == "none" else reasoning_effort
        resp = self._post(f"{self.base_url.removesuffix('/v1')}/api/chat", body)
        if resp.status_code in (404, 405, 501) and not _is_ollama_error(resp):
            return self._chat_openai(messages, temperature, max_tokens, json_mode, reasoning_effort)
        return self._content(resp, lambda data: data["message"]["content"])

    def _chat_openai(self, messages, temperature, max_tokens, json_mode, reasoning_effort) -> str:
        body: dict = {"model": self.model, "messages": messages, "temperature": temperature, "stream": False}
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        resp = self._post(f"{self.base_url}/chat/completions", body)
        return self._content(resp, lambda data: data["choices"][0]["message"]["content"])

    def _post(self, url: str, body: dict) -> httpx.Response:
        try:
            return httpx.post(url, json=body, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise AiUnavailable(f"cannot reach model server: {exc}") from exc

    @staticmethod
    def _content(resp: httpx.Response, pick) -> str:
        if resp.status_code != 200:
            raise AiUnavailable(f"model server HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return pick(resp.json())
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise AiUnavailable(f"unexpected model response: {exc}") from exc


def _is_ollama_error(resp: httpx.Response) -> bool:
    """Ollama's own 404 is {"error": "model ... not found"}: that's the answer, not a
    missing ``/api/chat``."""
    try:
        error = resp.json().get("error")
    except (ValueError, AttributeError):
        return False
    return isinstance(error, str) and "model" in error.lower()


def _native_message(message: dict) -> dict:
    """An OpenAI-style message (text and data-URI image parts) as Ollama's API takes it."""
    content = message["content"]
    if isinstance(content, str):
        return message
    out = {**message, "content": "\n".join(p["text"] for p in content if p["type"] == "text")}
    images = [p["image_url"]["url"].partition(",")[2] for p in content if p["type"] == "image_url"]
    return {**out, "images": images} if images else out
