"""Local embeddings (fastembed / ONNX): no network hop or per-call cost on the hot path."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np

from . import settings

_model = None
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="embed")


def load():
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(settings.EMBED_MODEL, threads=1)
        _embed_sync("warmup")


@lru_cache(maxsize=8192)
def _embed_sync(text: str) -> np.ndarray:
    v = next(iter(_model.embed([text])))
    return v / (np.linalg.norm(v) or 1.0)


async def embed(text: str) -> np.ndarray:
    if _model is None:
        await asyncio.get_running_loop().run_in_executor(_pool, load)
    return await asyncio.get_running_loop().run_in_executor(_pool, _embed_sync, text)


def cos(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


def to_pg(v: np.ndarray) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
