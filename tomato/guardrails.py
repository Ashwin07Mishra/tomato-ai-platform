"""PII redaction (before the provider and before logs), blocked topics, JSON-schema output validation."""
import asyncio
import json
import re
from collections import Counter

# Devanagari digits map 1:1 onto ASCII digits, so spans found on the translated text line up with the original.
DEVANAGARI = str.maketrans("०१२३४५६७८९", "0123456789")
D = r"[0-9]"
PATTERNS = [  # order matters: longer digit runs (Aadhaar) before phones
    ("EMAIL", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")),
    ("PAN", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}[0-9]{4}[A-Za-z](?![A-Za-z0-9])")),
    ("AADHAAR", re.compile(r"(?<![0-9])[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}(?![0-9])")),
    ("PHONE", re.compile(r"(?<![0-9+])(?:(?:\+|00)91[ -]?|0)?[6-9](?:[ -]?[0-9]){9}(?![0-9])")),
    ("PHONE", re.compile(r"(?<![0-9+])\+[1-9][0-9]{0,2}[ -]?[0-9](?:[ -]?[0-9]){6,13}(?![0-9])")),
]
TOKEN = re.compile(r"\[(EMAIL|PHONE|AADHAAR|PAN)_(\d+)\]")


class Redactor:
    """Replaces PII with stable placeholders ([PHONE_1]) and remembers them so the response can be restored."""

    def __init__(self):
        self.to_token: dict[tuple, str] = {}
        self.to_value: dict[str, str] = {}
        self.counts: Counter = Counter()

    def _token(self, kind: str, original: str, normalized: str) -> str:
        flat = re.sub(r"[ -]", "", normalized).lower()
        canon = (kind, re.sub(r"\D", "", flat)[-10:] if kind == "PHONE" else flat)  # +91 98765 43210 == 9876543210
        if canon not in self.to_token:
            self.counts[kind] += 1
            tok = f"[{kind}_{self.counts[kind]}]"
            self.to_token[canon], self.to_value[tok] = tok, original
        return self.to_token[canon]

    def text(self, s: str) -> str:
        if not s:
            return s
        for kind, rx in PATTERNS:
            norm = s.translate(DEVANAGARI)
            out, pos = [], 0
            for m in rx.finditer(norm):
                out += [s[pos:m.start()], self._token(kind, s[m.start():m.end()], m.group())]
                pos = m.end()
            if pos:
                s = "".join(out) + s[pos:]
        return s

    def messages(self, messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            m = dict(m)
            c = m.get("content")
            if isinstance(c, str):
                m["content"] = self.text(c)
            elif isinstance(c, list):
                m["content"] = [{**p, "text": self.text(p["text"])} if isinstance(p, dict) and "text" in p else p for p in c]
            if m.get("tool_calls"):
                m["tool_calls"] = [{**tc, "function": {**tc["function"], "arguments": self.text(tc["function"].get("arguments") or "")}}
                                   for tc in m["tool_calls"]]
            out.append(m)
        return out

    @property
    def found(self) -> bool:
        return bool(self.to_value)

    def restore(self, s: str | None) -> str | None:
        if not s or not self.to_value:
            return s
        return TOKEN.sub(lambda m: self.to_value.get(m.group(0), m.group(0)), s)

    def restore_completion(self, resp: dict) -> dict:
        for ch in resp.get("choices") or []:
            msg = ch.get("message") or {}
            msg["content"] = self.restore(msg.get("content"))
            for tc in msg.get("tool_calls") or []:
                tc["function"]["arguments"] = self.restore(tc["function"].get("arguments"))
        return resp


class StreamRestorer:
    """Restores placeholders in streamed deltas. A placeholder can be split across chunks,
    so an unfinished "[..." tail is held back until the next chunk."""

    def __init__(self, red: Redactor):
        self.red, self.buf = red, {}

    def feed(self, key, text: str | None, final: bool = False) -> str | None:
        if text is None and not final:
            return None
        s = self.buf.pop(key, "") + (text or "")
        i = s.rfind("[")
        if not final and i != -1 and "]" not in s[i:] and len(s) - i < 16:
            self.buf[key], s = s[i:], s[:i]
        return self.red.restore(s)

    def chunk(self, chunk: dict) -> dict:
        for ch in chunk.get("choices") or []:
            d, final = ch.get("delta") or {}, ch.get("finish_reason") is not None
            if "content" in d or final:
                d["content"] = self.feed((ch["index"], "c"), d.get("content"), final) or d.get("content")
            for tc in d.get("tool_calls") or []:
                f = tc.get("function") or {}
                if "arguments" in f:
                    f["arguments"] = self.feed((ch["index"], tc["index"]), f["arguments"])
            if final:  # flush any held tool-call fragments
                rest = {k: v for k, v in self.buf.items() if k[0] == ch["index"] and k[1] != "c"}
                for k, v in rest.items():
                    self.buf.pop(k)
                    d.setdefault("tool_calls", []).append({"index": k[1], "function": {"arguments": self.red.restore(v)}})
        return chunk


# ---------------------------------------------------------------- blocked topics

def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            return c or ""
    return ""


TOPIC_BLOCK, TOPIC_GREY = 0.33, 0.13  # MiniLM cosine vs "a question about <topic>": off-topic support messages <= 0.19, on-topic 0.10-0.48


async def blocked_topic(topics: list[str], text: str, vec, judge) -> tuple[str | None, str]:
    """Returns (topic, how). Keyword match first, then embedding similarity; only the grey zone pays for an LLM judge."""
    from .embed import embed, cos
    if not topics or not text.strip():
        return None, ""
    low = text.lower()
    for t in topics:
        if re.search(r"\b" + re.escape(t.lower()), low):
            return t, "keyword"
    q = await asyncio.shield(vec)
    best_t, best = None, -1.0
    for t in topics:
        s = cos(q, await embed(f"a question about {t}"))
        if s > best:
            best_t, best = t, s
    if best >= TOPIC_BLOCK:
        return best_t, f"semantic:{best:.2f}"
    if best >= TOPIC_GREY and await judge(best_t, text):
        return best_t, f"judge:{best:.2f}"
    return None, ""


# ---------------------------------------------------------------- JSON schema output

def output_schema(body: dict) -> dict | None:
    rf = body.get("response_format") or {}
    if rf.get("type") == "json_schema":
        return (rf.get("json_schema") or {}).get("schema") or {}
    return None


def check_json(text: str | None, schema: dict) -> tuple[str | None, list[str]]:
    """Returns (clean json text, errors)."""
    from jsonschema import Draft202012Validator
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s)
    try:
        obj = json.loads(s)
    except json.JSONDecodeError as e:
        return None, [f"not valid JSON: {e.msg} at char {e.pos}"]
    errs = [f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message}" for e in Draft202012Validator(schema).iter_errors(obj)]
    return json.dumps(obj, ensure_ascii=False), errs[:10]
