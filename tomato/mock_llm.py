"""Fake OpenAI-compatible upstream for tests and the load test. Never enabled in production.

Behaviour is steered by the last user message:
  "MOCK_FAIL=503"        -> return that status
  "MOCK_SLOW=2.5"        -> sleep before answering
  "MOCK_TOOL=name"       -> answer with a tool call to `name`
  "MOCK_JSON=bad"        -> invalid JSON first, valid JSON once asked to repair
Env: MOCK_LATENCY_MS (time to first token), MOCK_CHUNKS, MOCK_CHUNK_MS, MOCK_FAIL_MODELS (comma list of models that always 503).
"""
import asyncio
import json
import os
import re
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
LATENCY = float(os.environ.get("MOCK_LATENCY_MS", "50")) / 1000
CHUNKS = int(os.environ.get("MOCK_CHUNKS", "10"))
CHUNK_MS = float(os.environ.get("MOCK_CHUNK_MS", "10")) / 1000
REQUESTS: list[dict] = []  # tests read this to assert what the upstream saw (e.g. no raw PII)


def _text(content) -> str:
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def _tokens(s: str) -> int:
    return max(1, len(s) // 4)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    REQUESTS.append(body)
    del REQUESTS[:-200]
    model = body.get("model", "mock")
    msgs = body.get("messages", [])
    last = _text(next((m.get("content") for m in reversed(msgs) if m.get("role") == "user"), ""))
    prompt_tokens = sum(_tokens(_text(m.get("content"))) for m in msgs)

    if model in os.environ.get("MOCK_FAIL_MODELS", "").split(","):
        return JSONResponse({"error": {"message": "mock outage"}}, status_code=503)
    if m := re.search(r"MOCK_FAIL=(\d{3})", last):
        return JSONResponse({"error": {"message": "mock failure"}}, status_code=int(m[1]), headers={"retry-after": "0"})
    await asyncio.sleep(float(m[1]) if (m := re.search(r"MOCK_SLOW=([\d.]+)", last)) else LATENCY)

    tool_calls = None
    if (m := re.search(r"MOCK_TOOL=(\w+)", last)) and body.get("tools") and not any(x.get("role") == "tool" for x in msgs):
        tool_calls = [{"id": "call_" + uuid.uuid4().hex[:12], "type": "function",
                       "function": {"name": m[1], "arguments": json.dumps({"order_id": "ORD-1001"})}}]
        text = None
    elif "MOCK_JSON=bad" in last and not any("invalid" in _text(x.get("content")).lower() for x in msgs if x.get("role") == "user"):
        text = '{"decision": "approve", "amount": "lots"'
    elif "MOCK_JSON" in last or (body.get("response_format") or {}).get("type") in ("json_object", "json_schema"):
        text = '{"decision": "approve", "amount": 250}'
    else:
        text = f"[{model}] echo: {last[:200]}"

    completion_tokens = _tokens(text or json.dumps(tool_calls))
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
             "total_tokens": prompt_tokens + completion_tokens}
    cid, created = "chatcmpl-" + uuid.uuid4().hex[:24], int(time.time())
    finish = "tool_calls" if tool_calls else "stop"

    if not body.get("stream"):
        return {"id": cid, "object": "chat.completion", "created": created, "model": model, "usage": usage,
                "choices": [{"index": 0, "finish_reason": finish,
                             "message": {"role": "assistant", "content": text, "tool_calls": tool_calls}}]}

    async def gen():
        def ev(delta, finish_reason=None, **kw):
            return "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                          "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}], **kw}) + "\n\n"
        yield ev({"role": "assistant", "content": ""})
        if tool_calls:
            tc = tool_calls[0]
            yield ev({"tool_calls": [{"index": 0, "id": tc["id"], "type": "function",
                                      "function": {"name": tc["function"]["name"], "arguments": ""}}]})
            args = tc["function"]["arguments"]
            for i in range(0, len(args), 8):
                yield ev({"tool_calls": [{"index": 0, "function": {"arguments": args[i:i + 8]}}]})
        else:
            step = max(1, len(text) // CHUNKS)
            for i in range(0, len(text), step):
                await asyncio.sleep(CHUNK_MS)
                yield ev({"content": text[i:i + step]})
        yield ev({}, finish)
        if (body.get("stream_options") or {}).get("include_usage"):
            yield "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                                         "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/v1/_requests")
async def requests_seen():
    return REQUESTS

