"""Provider adapters. Every adapter speaks OpenAI chat-completions format in and out."""
import json
import time
import uuid
from typing import AsyncIterator

import httpx

from .catalog import Model, provider_conf

# Params we forward upstream. Everything else (our own extensions like "prompt") is dropped.
FORWARD = {"messages", "temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "tools", "tool_choice",
           "response_format", "seed", "presence_penalty", "frequency_penalty", "n", "user", "parallel_tool_calls",
           "logprobs", "top_logprobs"}

client = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=3.0, read=30.0, write=10.0, pool=5.0),
    limits=httpx.Limits(max_connections=1000, max_keepalive_connections=200),
)


class ProviderError(Exception):
    """status 0 = network error or timeout."""

    def __init__(self, status: int, message: str, retry_after: float | None = None, chaos: bool = False):
        super().__init__(message)
        self.status, self.message, self.retry_after, self.chaos = status, message, retry_after, chaos

    @property
    def fallback_ok(self) -> bool:
        # 400/413/422 are the caller's fault: another provider would reject them too.
        return self.status in (0, 401, 403, 404, 408, 409, 425, 429) or self.status >= 500

    @property
    def retry_same(self) -> bool:
        return not self.chaos and (self.status == 429 or self.status >= 500)


def _error_from(r: httpx.Response, body: bytes) -> ProviderError:
    ra = r.headers.get("retry-after")
    try:
        ra = float(ra) if ra else None
    except ValueError:
        ra = None
    return ProviderError(r.status_code, body[:300].decode(errors="replace"), ra)


def _payload(model: Model, body: dict, drop: set) -> dict:
    p = {k: v for k, v in body.items() if k in FORWARD and k not in drop}
    p["model"] = model.upstream
    if "max_completion_tokens" in p and model.provider != "openai":
        p.setdefault("max_tokens", p.pop("max_completion_tokens"))
    return p


def normalize_chunk(chunk: dict, model: Model) -> dict:
    """Patch provider quirks so OpenAI SDKs can parse every chunk (e.g. Gemini omits tool_call index)."""
    chunk.setdefault("id", "chatcmpl-" + uuid.uuid4().hex[:24])
    chunk["object"] = "chat.completion.chunk"
    chunk.setdefault("created", int(time.time()))
    chunk["model"] = model.id
    for i, ch in enumerate(chunk.get("choices") or []):
        ch.setdefault("index", i)
        delta = ch.setdefault("delta", {})
        for j, tc in enumerate(delta.get("tool_calls") or []):
            tc.setdefault("index", j)
            if "id" in tc or "function" in tc and "name" in (tc["function"] or {}):
                tc.setdefault("type", "function")
    return chunk


def normalize_completion(resp: dict, model: Model) -> dict:
    resp.setdefault("id", "chatcmpl-" + uuid.uuid4().hex[:24])
    resp["object"] = "chat.completion"
    resp.setdefault("created", int(time.time()))
    resp["model"] = model.id
    for i, ch in enumerate(resp.get("choices") or []):
        ch.setdefault("index", i)
        for tc in (ch.get("message") or {}).get("tool_calls") or []:
            tc.setdefault("type", "function")
            tc.setdefault("id", "call_" + uuid.uuid4().hex[:24])
    resp.setdefault("usage", None)
    return resp


# ---------------------------------------------------------------- OpenAI-compatible (OpenAI, Groq, Gemini, OpenRouter, mock)

async def openai_complete(model: Model, body: dict, extra_headers: dict) -> dict:
    conf = provider_conf(model.provider)
    try:
        r = await client.post(f"{conf['base']}/chat/completions", json=_payload(model, body, conf.get("drop", set())),
                              headers={"Authorization": f"Bearer {conf['key']}", **extra_headers})
    except httpx.HTTPError as e:
        raise ProviderError(0, f"{type(e).__name__}: {e}") from None
    if r.status_code >= 400:
        raise _error_from(r, r.content)
    return normalize_completion(r.json(), model)


async def openai_stream(model: Model, body: dict, extra_headers: dict) -> AsyncIterator[dict]:
    conf = provider_conf(model.provider)
    payload = _payload(model, body, conf.get("drop", set()))
    payload["stream"] = True
    payload["stream_options"] = {"include_usage": True}  # usage = provider's own token counts
    try:
        async with client.stream("POST", f"{conf['base']}/chat/completions", json=payload,
                                 headers={"Authorization": f"Bearer {conf['key']}", **extra_headers}) as r:
            if r.status_code >= 400:
                raise _error_from(r, await r.aread())
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                chunk = json.loads(data)
                if chunk.get("error"):
                    raise ProviderError(502, str(chunk["error"])[:300])
                yield normalize_chunk(chunk, model)
    except httpx.HTTPError as e:
        raise ProviderError(0, f"{type(e).__name__}: {e}") from None


async def complete(model: Model, body: dict, extra_headers: dict | None = None) -> dict:
    if model.provider == "anthropic":
        from . import anthropic
        return await anthropic.complete(model, body)
    return await openai_complete(model, body, extra_headers or {})


def stream(model: Model, body: dict, extra_headers: dict | None = None) -> AsyncIterator[dict]:
    if model.provider == "anthropic":
        from . import anthropic
        return anthropic.stream(model, body)
    return openai_stream(model, body, extra_headers or {})
