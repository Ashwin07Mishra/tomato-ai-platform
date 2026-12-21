"""Local embeddings (fastembed / ONNX): no network hop or per-call cost on the hot path.

Embeddings run in a process pool, not threads: tokenisation and numpy hold the GIL, and on threads they
stalled the gateway's event loop under load (p95 overhead 110 ms -> see README load test)."""
import asyncio
import multiprocessing
import os
import signal
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache

import numpy as np

from . import settings

_model = None
_pool: ProcessPoolExecutor | None = None
WORKERS = int(os.environ.get("EMBED_WORKERS", min(8, max(2, (os.cpu_count() or 4) // 2))))


def _init_worker():
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C goes to the parent, which shuts the pool down
    _load_model()


def _load_model():
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(settings.EMBED_MODEL, threads=1)


@lru_cache(maxsize=8192)
def _embed_sync(text: str) -> np.ndarray:
    _load_model()
    v = next(iter(_model.embed([text])))
    return (v / (np.linalg.norm(v) or 1.0)).astype(np.float32)


def load():
    """Start the pool and load the model in every worker (called at startup, off the request path)."""
    global _pool
    if _pool is None:
        # spawn, not fork: forked children inherited uvicorn's SIGTERM handler and its threads, and outlived restarts
        _pool = ProcessPoolExecutor(max_workers=WORKERS, initializer=_init_worker, mp_context=multiprocessing.get_context("spawn"))
        list(_pool.map(_embed_sync, [f"warmup {i}" for i in range(WORKERS * 2)]))


async def embed(text: str) -> np.ndarray:
    if _pool is None:
        await asyncio.get_running_loop().run_in_executor(None, load)
    return await asyncio.get_running_loop().run_in_executor(_pool, _embed_sync, text)


def cos(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


def to_pg(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
