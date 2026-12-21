"""Semantic cache. How it avoids serving a wrong answer:
1. scope: team + requested route + hash of everything except the last user turn (system prompt, history, tools,
   response_format, sampling params). Only the last user turn is compared semantically.
2. guard: numbers, quoted strings and negation words of the last turn must match exactly
   ("refund order 1234" never hits "refund order 1235"; "cancel" never hits "don't cancel").
3. similarity >= team threshold (default 0.93), TTL per team.
4. never cached: tool-call responses, turns answering a tool result, requests carrying PII, n>1, temperature>=1,
   truncated or failed responses, schema-invalid JSON.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from . import db
from .embed import embed, to_pg
from .guardrails import DEVANAGARI

NEGATIONS = {"not", "no", "never", "dont", "don't", "cannot", "can't", "cant", "won't", "wont", "isn't", "isnt", "without",
             "nahi", "nahin", "mat", "na", "नहीं", "मत", "except", "unless", "neither", "nor", "stop", "cancel", "undo"}
SCOPE_PARAMS = ("tools", "tool_choice", "response_format", "max_tokens", "max_completion_tokens", "stop", "seed", "temperature", "top_p")


def guard(text: str) -> str:
    t = text.translate(DEVANAGARI).lower()
    nums = sorted(set(re.findall(r"\d+(?:[.,]\d+)*", t)))
    quoted = sorted(set(re.findall(r"[\"'“‘]([^\"'”’]{1,60})[\"'”’]", text)))
    negs = sorted({w for w in re.findall(r"[\w'’]+|[\u0900-\u097f]+", t) if w.replace("’", "'") in NEGATIONS})
    return json.dumps([nums, quoted, negs], ensure_ascii=False)


def scope(route: str, messages: list[dict], body: dict) -> str:
    material = {"route": route, "history": messages[:-1], "params": {k: body.get(k) for k in SCOPE_PARAMS if k in body}}
    return hashlib.sha256(json.dumps(material, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def eligible(body: dict, messages: list[dict], pii_found: bool) -> bool:
    return (bool(messages) and messages[-1].get("role") == "user" and not pii_found
            and (body.get("n") or 1) == 1 and (body.get("temperature") or 0) < 1.0)


def storable(resp: dict) -> bool:
    ch = (resp.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    return ch.get("finish_reason") == "stop" and not msg.get("tool_calls") and bool(msg.get("content"))


async def lookup(team: dict, scope_hash: str, guard_s: str, text: str) -> tuple[dict | None, float | None]:
    v = to_pg(await embed(text))
    row = await db.pool.fetchrow(
        """SELECT response, 1 - (embedding <=> $3::vector) AS sim FROM cache_entries
           WHERE team_id = $1 AND scope = $2 AND guard = $4 AND expires_at > now()
           ORDER BY embedding <=> $3::vector LIMIT 1""", team["id"], scope_hash, v, guard_s)
    if row and row["sim"] >= team["cache_threshold"]:
        return row["response"], float(row["sim"])
    return None, float(row["sim"]) if row else None


async def store(team: dict, scope_hash: str, guard_s: str, text: str, resp: dict):
    v = to_pg(await embed(text))
    await db.pool.execute(
        "INSERT INTO cache_entries (team_id, scope, guard, prompt, embedding, response, expires_at) VALUES ($1,$2,$3,$4,$5::vector,$6,$7)",
        team["id"], scope_hash, guard_s, text[:2000], v, resp,
        datetime.now(timezone.utc) + timedelta(seconds=team["cache_ttl_s"]))


async def purge_expired():
    await db.pool.execute("DELETE FROM cache_entries WHERE expires_at < now()")
