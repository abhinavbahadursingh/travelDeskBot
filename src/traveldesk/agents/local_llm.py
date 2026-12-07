"""A local model behind an OpenAI-compatible API (mlx_lm.server), for cheap tasks.

claude_agent._plain_json tries it first for the task kinds in LOCAL_LLM_TASKS and
falls back to Anthropic on any problem, so nothing here raises to a traveller:
every failure is a LocalError with a short reason that is logged in ai_usage.

The server runs one request at a time, so calls queue on a semaphore of 1. The
timeout covers the wait in that queue and the request together.
"""

from __future__ import annotations

import re
import threading
import time

import httpx

_slot = threading.Semaphore(1)
_THINK = re.compile(r"<think>.*?</think>", re.S)
# Chat-template tokens some mlx_lm.server versions leave in the text, e.g. <|im_end|>.
_SPECIAL = re.compile(r"<\|[a-z_]+\|>")

# Replaced in tests: no real network.
_post = httpx.post


class LocalError(Exception):
    """The local answer can't be used; `reason` is a short tag such as timeout or invalid_json,
    `detail` what the model answered when that helps (e.g. its date_from)."""

    def __init__(self, reason: str, detail: str | None = None):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def chat(
    system: str, prompt: str, *, base_url: str, model: str, max_tokens: int, timeout_s: float
) -> tuple[str, dict]:
    """One chat completion at temperature 0. Returns (text, usage), with usage as
    {"input_tokens", "output_tokens"} when the server reports them, else {}."""
    deadline = time.monotonic() + timeout_s
    if not _slot.acquire(timeout=timeout_s):
        raise LocalError("busy")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LocalError("busy")
        try:
            resp = _post(
                f"{base_url.rstrip('/')}/chat/completions",
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    "stream": False,
                },
                timeout=remaining,
            )
        except httpx.TimeoutException as e:
            raise LocalError("timeout") from e
        except httpx.HTTPError as e:
            raise LocalError("connection") from e
    finally:
        _slot.release()
    if resp.status_code != 200:
        raise LocalError(f"http_{resp.status_code}")
    try:
        body = resp.json()
        text = body["choices"][0]["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError) as e:
        raise LocalError("bad_response") from e
    u = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    usage = (
        {"input_tokens": u.get("prompt_tokens") or 0, "output_tokens": u.get("completion_tokens") or 0}
        if u
        else {}
    )
    return _SPECIAL.sub("", _THINK.sub("", text)).strip(), usage
