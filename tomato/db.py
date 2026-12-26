import json
from pathlib import Path

import asyncpg
import redis.asyncio as aioredis

from . import settings

pool: asyncpg.Pool | None = None
redis: aioredis.Redis | None = None


async def _init_conn(conn):
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def connect(min_size=2, max_size=20):
    global pool, redis
    if pool:  # tomato.serve runs every service in one process on one shared pool
        return
    conn = await asyncpg.connect(settings.DATABASE_URL)
    try:  # serialize concurrent schema setup across services
        await conn.execute("SELECT pg_advisory_lock(424242)")
        await conn.execute((Path(__file__).parent / "schema.sql").read_text())
        await conn.execute("SELECT pg_advisory_unlock(424242)")
    finally:
        await conn.close()
    pool = await asyncpg.create_pool(settings.DATABASE_URL, min_size=min_size, max_size=max_size, init=_init_conn)
    redis = aioredis.from_url(settings.REDIS_URL, decode_responses=True)


async def close():
    global pool, redis
    p, r, pool, redis = pool, redis, None, None
    if p:
        await p.close()
    if r:
        await r.aclose()
