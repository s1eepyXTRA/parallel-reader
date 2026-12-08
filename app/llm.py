"""Thin Ollama client, local only."""
from __future__ import annotations

import json
import os
import re
from typing import Callable

import httpx

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")

# Ollama reloads a model when num_ctx changes, so every call shares one value.
NUM_CTX = 12288
# How long Ollama keeps the model in video memory after the last request.
KEEP_ALIVE = "5m"
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


class OllamaError(RuntimeError):
    pass


class OllamaUnavailable(OllamaError):
    pass


def list_models() -> list[str]:
    try:
        resp = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=3)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise OllamaUnavailable(str(exc)) from exc
    return sorted(m["name"] for m in resp.json().get("models", []))


def chat(model: str, system: str, user: str, *, schema: dict | None = None, max_tokens: int = 2048,
         temperature: float = 0.2, on_text: Callable[[str], None] | None = None,
         history: list[dict] | None = None) -> str:
    """Stream a chat response and return its text. on_text gets the text so far and may
    raise to abort the request (used for preempting background work). history is earlier
    messages of a conversation, placed before this one."""
    body: dict = {
        "model": model,
        "stream": True,
        "think": False,
        "keep_alive": KEEP_ALIVE,
        "messages": [{"role": "system", "content": system}, *(history or []), {"role": "user", "content": user}],
        "options": {"temperature": temperature, "num_ctx": NUM_CTX, "num_predict": max_tokens},
    }
    if schema:
        body["format"] = schema
    text = _stream(body, on_text)
    return _THINK_RE.sub("", text).strip()


def _stream(body: dict, on_text) -> str:
    chunks: list[str] = []
    timeout = httpx.Timeout(connect=5, read=300, write=30, pool=5)
    try:
        with httpx.stream("POST", f"{OLLAMA_URL}/api/chat", json=body, timeout=timeout) as resp:
            if resp.status_code == 400 and body.get("think") is False:
                detail = resp.read().decode("utf-8", "replace")
                if "think" in detail:  # the model has no thinking switch at all
                    retry = {k: v for k, v in body.items() if k != "think"}
                    return _stream(retry, on_text)
                raise OllamaError(detail)
            if resp.status_code != 200:
                raise OllamaError(resp.read().decode("utf-8", "replace"))
            for line in resp.iter_lines():
                if not line:
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise OllamaError(event["error"])
                piece = event.get("message", {}).get("content", "")
                if piece:
                    chunks.append(piece)
                    if on_text:
                        on_text("".join(chunks))
                if event.get("done"):
                    break
    except httpx.TransportError as exc:
        raise OllamaUnavailable(str(exc)) from exc
    return "".join(chunks)


def chat_json(model: str, system: str, user: str, schema: dict, **kwargs) -> dict:
    text = chat(model, system, user, schema=schema, **kwargs)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise OllamaError(f"Модель вернула некорректный JSON: {exc}") from exc
