"""Prompt registry: versioned templates with {{variables}}; labels (production, staging) point at versions.
Promoting = moving a label. The gateway re-reads labels every CONFIG_TTL seconds, so no deploy is needed."""
import re
import time

from . import db, settings

VAR = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_cache: dict[tuple, tuple[float, dict | None]] = {}


class PromptError(Exception):
    pass


def variables_of(messages: list[dict]) -> list[str]:
    seen = []
    for m in messages:
        for v in VAR.findall(m.get("content") or ""):
            if v not in seen:
                seen.append(v)
    return seen


def render(messages: list[dict], variables: dict) -> list[dict]:
    missing = [v for v in variables_of(messages) if v not in variables]
    if missing:
        raise PromptError(f"missing prompt variables: {', '.join(missing)}")
    return [{**m, "content": VAR.sub(lambda x: str(variables[x.group(1)]), m.get("content") or "")} for m in messages]


async def resolve(team_id: int, ref: dict) -> dict:
    """ref = {"name": ..., "label": "production"} or {"name": ..., "version": 3}. Returns the version row."""
    name = ref.get("name")
    if not name:
        raise PromptError("prompt.name is required")
    sel = ("v", int(ref["version"])) if ref.get("version") is not None else ("l", ref.get("label") or "production")
    key = (team_id, name, sel)
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        row = hit[1]
    else:
        if sel[0] == "v":
            q = """SELECT p.name, v.version, v.messages, v.params FROM prompts p JOIN prompt_versions v ON v.prompt_id = p.id
                   WHERE p.team_id = $1 AND p.name = $2 AND v.version = $3"""
        else:
            q = """SELECT p.name, v.version, v.messages, v.params FROM prompts p
                   JOIN prompt_labels l ON l.prompt_id = p.id AND l.label = $3
                   JOIN prompt_versions v ON v.prompt_id = p.id AND v.version = l.version
                   WHERE p.team_id = $1 AND p.name = $2"""
        r = await db.pool.fetchrow(q, team_id, name, sel[1])
        row = dict(r) if r else None
        _cache[key] = (time.monotonic() + settings.CONFIG_TTL, row)
    if not row:
        raise PromptError(f"prompt '{name}' ({sel[0] == 'v' and 'version' or 'label'} {sel[1]}) not found")
    return row


async def apply(team_id: int, body: dict) -> tuple[dict, str, int]:
    """Expand body["prompt"] into messages + default params. Returns (new body, name, version)."""
    ref = body.pop("prompt")
    row = await resolve(team_id, ref)
    msgs = render(row["messages"], ref.get("variables") or {})
    out = {**(row["params"] or {}), **body}
    out["messages"] = msgs + list(body.get("messages") or [])
    return out, row["name"], row["version"]
