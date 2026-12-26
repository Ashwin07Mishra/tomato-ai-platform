"""Integration tests against a running gateway whose providers are the mock upstream.
Start the stack with `make dev` (or see README), then `uv run pytest`."""
import os
import time
import uuid

import httpx
import pytest
from openai import OpenAI

GW = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
MOCK = os.environ.get("MOCK_URL", "http://127.0.0.1:9000")
DB = os.environ.get("DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5433/tomato")

try:
    httpx.get(f"{GW}/healthz", timeout=2).raise_for_status()
except Exception:
    pytest.skip("gateway not running", allow_module_level=True)


def team(**kw) -> str:
    r = httpx.post(f"{GW}/api/eval/team", json=kw)
    r.raise_for_status()
    return r.json()["api_key"]


def chat(key, content, headers=None, **body):
    return httpx.post(f"{GW}/v1/chat/completions", headers={"Authorization": f"Bearer {key}", **(headers or {})},
                      json={"model": "auto", "messages": [{"role": "user", "content": content}], **body}, timeout=30)


def uniq(s):
    return f"{s} [{uuid.uuid4().hex[:6]}]"


def test_openai_sdk_stream_and_tools():
    client = OpenAI(base_url=f"{GW}/v1", api_key=team())
    r = client.chat.completions.create(model="auto", messages=[{"role": "user", "content": uniq("hi")}])
    assert r.choices[0].message.content and r.usage.total_tokens > 0

    text = "".join(c.choices[0].delta.content or "" for c in
                   client.chat.completions.create(model="auto", stream=True, messages=[{"role": "user", "content": uniq("stream")}])
                   if c.choices)
    assert "stream" in text

    tools = [{"type": "function", "function": {"name": "lookup_order", "parameters": {
        "type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}]
    args, name = "", ""
    chunks = list(client.chat.completions.create(model="auto", stream=True, tools=tools, stream_options={"include_usage": True},
                                                 messages=[{"role": "user", "content": "MOCK_TOOL=lookup_order"}]))
    for c in chunks:
        for tc in (c.choices[0].delta.tool_calls or []) if c.choices else []:
            name += tc.function.name or ""
            args += tc.function.arguments or ""
    assert name == "lookup_order" and '"ORD-1001"' in args
    assert chunks[-1].usage and chunks[-1].usage.completion_tokens > 0


def test_unknown_model_routes_by_team_policy():
    r = chat(team(), uniq("hello"), model="definitely-not-a-model")
    assert r.status_code == 200 and r.headers["x-tomato-policy"] == "cheapest"


def test_bad_key_401():
    r = chat("tmt-nope", "hi")
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("stream", [False, True])
def test_chaos_each_provider_still_succeeds(stream):
    key = team()
    for p in httpx.get(f"{GW}/api/eval/providers").json()["providers"]:
        r = chat(key, uniq("chaos"), headers={"X-Tomato-Chaos": f"fail-provider={p}"}, stream=stream)
        assert r.status_code == 200, r.text
        assert r.headers["x-tomato-provider"] != p


def test_chaos_on_primary_shows_fallback():
    key = team()
    primary = chat(key, uniq("p")).headers["x-tomato-provider"]
    r = chat(key, uniq("p"), headers={"X-Tomato-Chaos": f"fail-provider={primary}"})
    assert r.status_code == 200 and r.headers["x-tomato-fallback"] == "1" and r.headers["x-tomato-provider"] != primary


def test_pinned_model_rate_limited_is_429_not_503():
    key = team()
    r = chat(key, "MOCK_FAIL=429 " + uniq(""), model="mock-fast", headers={"X-Tomato-No-Fallback": "1"})
    assert r.status_code == 429 and r.json()["error"]["code"] == "provider_rate_limited"


def test_chaos_all_providers_503():
    providers = ",".join(httpx.get(f"{GW}/api/eval/providers").json()["providers"])
    r = chat(team(), uniq("x"), headers={"X-Tomato-Chaos": f"fail-provider={providers}"})
    assert r.status_code == 503 and r.json()["error"]["attempts"]


def test_upstream_5xx_falls_back_and_400_does_not():
    key = team()
    r = chat(key, "MOCK_FAIL=503 " + uniq(""), model="mock-fast")  # mock fails for every model -> all fail
    assert r.status_code == 503
    r = chat(key, "MOCK_FAIL=400 " + uniq(""))
    assert r.status_code == 400 and r.json()["error"]["code"] == "provider_bad_request"


def test_rpm_limit():
    key = team(rpm=3)
    codes = [chat(key, uniq("rl")).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    r = chat(key, uniq("rl"))
    assert r.json()["error"]["code"] == "rate_limit_exceeded" and int(r.headers["retry-after"]) >= 1


def test_budget_limit():
    key = team(budget_inr=0.0001)
    statuses = []
    for _ in range(6):
        statuses.append(chat(key, uniq("spend money " * 50)).status_code)
        time.sleep(0.2)  # charging is async, after the response
    assert statuses[0] == 200 and statuses[-1] == 429
    r = chat(key, "x")
    assert r.json()["error"]["code"] == "budget_exceeded"


def test_pii_never_reaches_provider_and_is_restored_for_caller():
    key = team()
    secret = "my phone 9876501234, email ravi.s@tomato.in, aadhaar 3456 7890 1234, pan BCDEF2345G"
    r = chat(key, secret)
    assert r.status_code == 200
    seen = httpx.get(f"{MOCK}/v1/_requests").json()[-1]["messages"][-1]["content"]
    for raw in ("9876501234", "ravi.s@tomato.in", "3456 7890 1234", "BCDEF2345G"):
        assert raw not in seen
        assert raw in r.json()["choices"][0]["message"]["content"]  # mock echoes; gateway restores for the caller


def test_blocked_topic_keyword():
    key = team(blocked_topics=["politics", "cryptocurrency"])
    r = chat(key, "Let's talk about politics today")
    assert r.status_code == 400 and r.json()["error"]["code"] == "blocked_topic"
    r = chat(key, "Tell me about the BJP vs Congress debate")  # semantic, no keyword
    assert r.status_code == 400
    assert chat(key, uniq("Where is my biryani order?")).status_code == 200


def test_json_schema_repair():
    schema = {"type": "object", "required": ["decision", "amount"],
              "properties": {"decision": {"enum": ["approve", "deny"]}, "amount": {"type": "number"}}}
    rf = {"type": "json_schema", "json_schema": {"name": "refund", "schema": schema}}
    r = chat(team(), "MOCK_JSON=bad " + uniq(""), response_format=rf)
    assert r.status_code == 200 and r.headers["x-tomato-schema"] == "repaired"
    assert r.json()["choices"][0]["message"]["content"] == '{"decision": "approve", "amount": 250}'


def test_semantic_cache_hit_guard_and_isolation():
    a, b = team(), team()
    q = f"What is the refund policy for order {uuid.uuid4().int % 10**6}?"
    assert chat(a, q).headers["x-tomato-cache"] in ("miss", "timeout")
    time.sleep(1)  # the cache write is indexed asynchronously by the worker
    assert chat(a, q).headers["x-tomato-cache"] == "hit"                                  # tier 1: exact
    para = q.replace("What is the", "what's the")
    states = [chat(a, para).headers["x-tomato-cache"] for _ in range(2)]                  # tier 2: semantic
    assert "hit" in states, states                                                        # (a lookup over budget is a 'timeout')
    assert chat(a, q.replace("order ", "order 9")).headers["x-tomato-cache"] != "hit"     # different number
    assert chat(a, q.replace("What is", "What is not")).headers["x-tomato-cache"] != "hit"  # negation
    assert chat(b, q).headers["x-tomato-cache"] != "hit"                                  # other team
    assert chat(a, q, headers={"X-Tomato-Cache": "off"}).headers["x-tomato-cache"] == "off"


def test_trace_written_with_fields():
    key = team()
    r = chat(key, "trace me, mail me at t@x.io")
    tid = r.headers["x-tomato-trace-id"]
    import asyncio, asyncpg

    async def fetch():
        conn = await asyncpg.connect(DB)
        try:
            for _ in range(30):
                row = await conn.fetchrow("SELECT * FROM traces WHERE id=$1", uuid.UUID(tid))
                if row:
                    return row
                await asyncio.sleep(0.2)
        finally:
            await conn.close()
    row = asyncio.run(fetch())
    assert row and row["provider"] and row["prompt_tokens"] > 0 and row["cost_inr"] > 0
    assert "t@x.io" not in row["request"] and "[EMAIL_1]" in row["request"]
