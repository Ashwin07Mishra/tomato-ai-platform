import hashlib
import hmac
import secrets
import time

from . import db, settings

_cache: dict[str, tuple[float, dict | None]] = {}


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_key() -> tuple[str, str, str]:
    raw = "tmt-" + secrets.token_urlsafe(32)
    return raw, raw[:10], hash_key(raw)


async def create_key(conn, team_id: int, name: str = "default", rpm: int | None = None) -> str:
    raw, prefix, h = new_key()
    await conn.execute("INSERT INTO api_keys (team_id, name, prefix, key_hash, rpm) VALUES ($1,$2,$3,$4,$5)",
                       team_id, name, prefix, h, rpm)
    return raw


async def lookup(raw: str) -> dict | None:
    """Key -> {key_id, rpm, team: {...}, routes: {...}}. Cached in-process for CONFIG_TTL seconds,
    which is how fast budget/policy/route edits reach the hot path without a deploy."""
    h = hash_key(raw)
    hit = _cache.get(h)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow("""SELECT k.id AS key_id, k.rpm AS key_rpm, k.revoked, t.*
                                     FROM api_keys k JOIN teams t ON t.id = k.team_id WHERE k.key_hash = $1""", h)
        ctx = None
        if row and not row["revoked"]:
            team = {k: v for k, v in dict(row).items() if k not in ("key_id", "key_rpm", "revoked")}
            for k in ("budget_inr",):
                team[k] = float(team[k]) if team[k] is not None else None
            routes = {r["name"]: dict(r) for r in await conn.fetch("SELECT * FROM routes WHERE team_id=$1", row["id"])}
            ctx = {"key_id": row["key_id"], "rpm": row["key_rpm"] if row["key_rpm"] is not None else row["rpm"],
                   "team": team, "routes": routes}
    _cache[h] = (time.monotonic() + settings.CONFIG_TTL, ctx)
    if len(_cache) > 50_000:
        _cache.clear()
    return ctx


async def service_key(team_name: str, policy: str = "best_quality") -> str:
    """Key for an internal service (eval runner, reference agent). Derived from SECRET_KEY, so parallel instances of a
    service share it and a restart does not revoke it under a running one. Changing SECRET_KEY rotates it."""
    if settings.SECRET_KEY == settings.DEV_SECRET:  # the default is public: never derive a credential from it
        raw = new_key()[0]
    else:
        raw = "tmt-" + hmac.new(settings.SECRET_KEY.encode(), f"service:{team_name}".encode(), hashlib.sha256).hexdigest()
    async with db.pool.acquire() as conn, conn.transaction():
        tid = await conn.fetchval("""INSERT INTO teams (name, policy) VALUES ($1, $2)
                                     ON CONFLICT (name) DO UPDATE SET name = excluded.name RETURNING id""", team_name, policy)
        await conn.execute("UPDATE api_keys SET revoked = true WHERE team_id = $1 AND name = 'service' AND key_hash <> $2", tid, hash_key(raw))
        await conn.execute("""INSERT INTO api_keys (team_id, name, prefix, key_hash) VALUES ($1, 'service', $2, $3)
                              ON CONFLICT (key_hash) DO UPDATE SET revoked = false""", tid, raw[:10], hash_key(raw))
    return raw
