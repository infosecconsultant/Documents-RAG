"""Thin client for the local Ollama server: chat, model list, model download."""
from __future__ import annotations

import json
from collections.abc import Iterator

import httpx

from . import config

# Answer models worth trying on this class of machine (2 x 24 GB GPUs).
# Sizes are the download sizes listed on ollama.com; a model runs fully on the
# GPUs when it fits in VRAM with a few GB to spare for context.
RECOMMENDED = [
    {"name": "gpt-oss:20b", "gb": 14, "note": "Default. Fast, fits on one GPU."},
    {"name": "qwen3.8:27b", "gb": 18, "note": "Newer 27B model, fits on one GPU."},
    {"name": "gemma4:31b", "gb": 20, "note": "Google 31B model, fits on one GPU."},
    {"name": "qwen3.6:35b", "gb": 23, "note": "35B model, uses both GPUs."},
    {"name": "qwen3.8:27b-q8_0", "gb": 30, "note": "27B at higher precision, uses both GPUs."},
    {"name": "gemma4:31b-it-q8_0", "gb": 34, "note": "31B at higher precision, uses both GPUs."},
    {"name": "llama3.3:70b", "gb": 43, "note": "70B model. Fills both GPUs; slower."},
    {"name": "deepseek-r1:70b", "gb": 43, "note": "70B reasoning model. Fills both GPUs; slowest to answer."},
    {"name": "gpt-oss:120b", "gb": 65, "note": "Larger than GPU memory: runs partly on CPU, slow."},
]

_caps: dict[str, list[str]] = {}


def running() -> bool:
    try:
        return httpx.get(f"{config.OLLAMA}/api/version", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False


def installed() -> list[dict]:
    r = httpx.get(f"{config.OLLAMA}/api/tags", timeout=10)
    r.raise_for_status()
    return r.json().get("models", [])


def has_model(name: str) -> bool:
    want = name if ":" in name else name + ":latest"
    return any(m["name"] == want for m in installed())


def capabilities(model: str) -> list[str]:
    if model not in _caps:
        try:
            r = httpx.post(f"{config.OLLAMA}/api/show", json={"model": model}, timeout=20)
            _caps[model] = r.json().get("capabilities", []) if r.status_code == 200 else []
        except httpx.HTTPError:
            return []
    return _caps[model]


def pull(name: str) -> Iterator[dict]:
    """Download a model, yielding progress dicts {status, completed, total}."""
    with httpx.Client(timeout=None) as client:
        with client.stream("POST", f"{config.OLLAMA}/api/pull", json={"model": name}) as r:
            if r.status_code != 200:
                r.read()
                raise RuntimeError(f"Ollama could not download {name}: {r.text[:200]}")
            for line in r.iter_lines():
                if line:
                    event = json.loads(line)
                    if event.get("error"):
                        raise RuntimeError(event["error"])
                    yield event


def _payload(messages: list[dict], model: str | None, stream: bool) -> dict:
    model = model or config.chat_model()
    payload = {"model": model, "stream": stream, "messages": messages,
               "options": {"temperature": 0.1, "num_ctx": 16384}}
    if "thinking" in capabilities(model):
        # The excerpts do the work, so keep reasoning short. gpt-oss only
        # accepts effort levels; other reasoning models can switch it off.
        payload["think"] = "low" if model.startswith("gpt-oss") else False
    return payload


def chat_stream(messages: list[dict], model: str | None = None) -> Iterator[str]:
    with httpx.Client(timeout=None) as client:
        with client.stream("POST", f"{config.OLLAMA}/api/chat",
                           json=_payload(messages, model, True)) as r:
            if r.status_code != 200:
                r.read()
                raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:300]}")
            for line in r.iter_lines():
                if line:
                    piece = json.loads(line).get("message", {}).get("content")
                    if piece:
                        yield piece


def chat(messages: list[dict], model: str | None = None) -> str:
    r = httpx.post(f"{config.OLLAMA}/api/chat", json=_payload(messages, model, False), timeout=600)
    if r.status_code != 200:
        raise RuntimeError(f"Ollama error {r.status_code}: {r.text[:300]}")
    return r.json().get("message", {}).get("content", "").strip()
