"""Pure-logic tests: no services needed."""
import time

from tomato import cache, resilience
from tomato.guardrails import Redactor, StreamRestorer, check_json
from tomato.resilience import Breaker, parse_chaos


def test_pii_redaction_and_restore():
    r = Redactor()
    s = ("Call me on +91 98765 43210 or 9876543210, mail priya.k@example.co.in, "
         "aadhaar 2345 6789 0123, PAN ABCDE1234F, फ़ोन ९८७६५४३२१०")
    out = r.text(s)
    for raw in ("98765 43210", "9876543210", "priya.k@example.co.in", "2345 6789 0123", "ABCDE1234F", "९८७६५४३२१०"):
        assert raw not in out, raw
    assert "[EMAIL_1]" in out and "[AADHAAR_1]" in out and "[PAN_1]" in out and "[PHONE_1]" in out
    assert out.count("[PHONE_1]") == 3  # same number, three spellings (incl. Devanagari) -> one placeholder
    assert r.restore(out).count("+91 98765 43210") == 3  # restored as the first spelling seen
    assert "priya.k@example.co.in" in r.restore(out)


def test_pii_leaves_normal_text_alone():
    r = Redactor()
    s = "Order ORD-1001 cost ₹499 on 2025-12-01, refund 250 rupees, pincode 560001"
    assert r.text(s) == s and not r.found


def test_stream_restorer_handles_split_placeholder():
    r = Redactor()
    r.text("mail a@b.com")
    sr = StreamRestorer(r)
    parts = [sr.feed("c", "Sent to [EMA"), sr.feed("c", "IL_1] done"), sr.feed("c", "", final=True)]
    assert "".join(parts) == "Sent to a@b.com done"


def test_cache_guard_and_scope():
    assert cache.guard("Where is order 1234?") != cache.guard("Where is order 1235?")
    assert cache.guard("cancel my order") != cache.guard("don't cancel my order")
    assert cache.guard("What is the refund policy?") == cache.guard("what's your refund policy")
    a = [{"role": "system", "content": "A"}, {"role": "user", "content": "hi"}]
    b = [{"role": "system", "content": "B"}, {"role": "user", "content": "hi"}]
    assert cache.scope("auto", a, {}) != cache.scope("auto", b, {})
    assert cache.scope("auto", a, {}) != cache.scope("gpt-4o-mini", a, {})


def test_breaker_lifecycle(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    b = Breaker()
    for _ in range(4):
        b.failure()
    assert b.state == "closed" and b.allow()
    b.failure()
    assert b.state == "open" and not b.allow()           # 5 consecutive failures
    now[0] += 31
    assert b.allow() and b.state == "half_open"           # one probe after cooldown
    assert not b.allow()                                  # ...and only one
    b.failure()
    assert b.state == "open" and b.cooldown == 60         # failed probe: re-open, cooldown doubles
    now[0] += 61
    assert b.allow()
    b.success()
    assert b.state == "closed" and b.cooldown == 30


def test_chaos_header_parsing():
    assert parse_chaos("fail-provider=groq") == {"groq"}
    assert parse_chaos("fail-provider=groq,gemini") == {"groq", "gemini"}
    assert parse_chaos(None) == set()


def test_policies_order(monkeypatch):
    monkeypatch.setattr(resilience.catalog.settings, "MOCK_LLM_URL", "http://x")
    team = {"policy": "cheapest", "allowed_models": None}
    cheap, *_ = resilience.candidates(team, {}, "auto", False)[0]
    assert cheap.id == "mock-fast"
    best = resilience.candidates({**team, "policy": "best_quality"}, {}, "auto", False)[0][0]
    assert best.id == "mock-smart"
    pinned = resilience.candidates(team, {}, "mock-smart", False)
    assert pinned[0][0].id == "mock-smart" and pinned[1] == "pinned"


def test_check_json():
    schema = {"type": "object", "required": ["amount"], "properties": {"amount": {"type": "number"}}}
    assert check_json('```json\n{"amount": 5}\n```', schema) == ('{"amount": 5}', [])
    assert check_json('{"amount": "lots"}', schema)[1]
    assert check_json('{"amount": 5', schema)[0] is None


def test_tool_calls_portable_across_providers():
    from tomato.providers import _portable_tool_calls
    msgs = [{"role": "assistant", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "f", "arguments": "{}"},
                                                  "extra_content": {"google": {"thought_signature": "sig"}}}]},
            {"role": "assistant", "tool_calls": [{"id": "2", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}]
    g = _portable_tool_calls(msgs, "gemini")
    assert g[0]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "sig"          # real signature kept
    assert g[1]["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "skip_thought_signature_validator"
    assert "extra_content" not in _portable_tool_calls(msgs, "groq")[0]["tool_calls"][0]
    assert "extra_content" in msgs[0]["tool_calls"][0]                                               # input not mutated
