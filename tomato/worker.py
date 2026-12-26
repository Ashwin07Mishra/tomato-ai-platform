"""Async pipeline consumer, off the hot path entirely:
  stream "traces"      -> Postgres traces, in batches. At-least-once; redelivered duplicates are dropped by the primary key.
  stream "cache_index" -> embed (if the gateway did not already) + insert into the semantic cache."""
import asyncio
import json
import logging
import uuid
from datetime import datetime

from redis.exceptions import ResponseError

from . import cache, db, embed
from .traces import STREAM

GROUP = "writers"
COLUMNS = ["id", "ts", "team_id", "key_id", "session", "route", "provider", "model", "variant", "stream", "status", "error",
           "prompt_tokens", "completion_tokens", "cost_inr", "latency_ms", "ttft_ms", "provider_ms", "overhead_ms",
           "cache_hit", "cache", "fallback", "attempts", "prompt_name", "prompt_version", "pii", "schema_status", "request", "response"]
INSERT = f"""INSERT INTO traces ({','.join(COLUMNS)}) VALUES ({','.join(f'${i + 1}' for i in range(len(COLUMNS)))})
             ON CONFLICT (id) DO NOTHING"""
log = logging.getLogger("tomato.worker")


def row(t: dict) -> tuple:
    t = {**t, "id": uuid.UUID(t["id"]), "ts": datetime.fromisoformat(t["ts"])}
    t.setdefault("cache_hit", False)
    t.setdefault("fallback", False)
    for k in ("prompt_tokens", "completion_tokens"):
        t[k] = int(t.get(k) or 0)
    t["cost_inr"] = float(t.get("cost_inr") or 0)
    return tuple(t.get(c) for c in COLUMNS)


async def flush(entries):
    ids, rows = [], []
    for msg_id, fields in entries:
        ids.append(msg_id)
        try:
            rows.append(row(json.loads(fields["t"])))
        except Exception as e:  # a malformed trace must not wedge the pipeline
            log.warning("skipping bad trace %s: %s", msg_id, e)
    if rows:
        async with db.pool.acquire() as conn:
            await conn.executemany(INSERT, rows)
    if ids:
        await db.redis.xack(STREAM, GROUP, *ids)
        await db.redis.xdel(STREAM, *ids)  # acked entries would otherwise stay in Redis until MAXLEN
    return len(rows)


async def index_cache(entries):
    async def one(msg_id, fields):
        try:
            p = json.loads(fields["c"])
            vec = p["vec"] if p.get("vec") else (await embed.embed(p["text"])).tolist()
            await cache.store(p, vec)
        except Exception as e:
            log.warning("cache index failed %s: %s", msg_id, e)
    await asyncio.gather(*(one(m, f) for m, f in entries))
    if entries:
        ids = [m for m, _ in entries]
        await db.redis.xack(cache.INDEX_STREAM, GROUP, *ids)
        await db.redis.xdel(cache.INDEX_STREAM, *ids)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    await db.connect(max_size=4)
    for stream in (STREAM, cache.INDEX_STREAM):
        try:
            await db.redis.xgroup_create(stream, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
    me = f"writer-{uuid.uuid4().hex[:8]}"  # not the pid: containers all share pid 1
    # pick up anything a crashed writer read but never acked
    _, claimed, *_ = await db.redis.xautoclaim(STREAM, GROUP, me, min_idle_time=30_000, start_id="0-0", count=1000)
    if claimed:
        log.info("recovered %d pending traces", await flush(claimed))
    tick = 0
    while True:
        resp = await db.redis.xreadgroup(GROUP, me, {STREAM: ">", cache.INDEX_STREAM: ">"}, count=500, block=1000)
        for stream, entries in resp or []:
            await (flush(entries) if stream == STREAM else index_cache(entries))
        tick += 1
        if tick % 600 == 0:
            await cache.purge_expired()


if __name__ == "__main__":
    asyncio.run(main())
