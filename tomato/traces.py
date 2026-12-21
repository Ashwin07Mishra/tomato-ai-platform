"""Gateway side of the trace pipeline: one XADD per request, never awaited by the client response."""
import asyncio
import json
import logging

from . import db

STREAM = "traces"
MAXLEN = 200_000  # bounded: if the worker is down we drop the oldest traces, we never grow Redis without limit
log = logging.getLogger("tomato.traces")
_tasks: set = set()


async def _emit(trace: dict):
    try:
        await db.redis.xadd(STREAM, {"t": json.dumps(trace, default=str)}, maxlen=MAXLEN, approximate=True)
    except Exception as e:  # tracing must never break serving
        log.warning("trace dropped: %s", e)


def emit(trace: dict):
    background(_emit(trace))


def background(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
