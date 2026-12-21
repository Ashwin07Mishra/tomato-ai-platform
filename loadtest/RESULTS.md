# Load test results

Machine: one laptop (Intel i9-12900H, 6P+8E cores, 20 threads), running **everything** at once: load generator,
mock upstream, gateway (4 uvicorn workers, 2 embedding processes each), trace worker, Postgres and Redis in Docker.
Mock upstream: 300 ms to first token, 20 chunks × 20 ms. Every prompt is unique, so the semantic cache runs on
every request and never hits: this is the cache's worst case. Command: `uv run python loadtest/run.py --concurrency 50 --requests 1000 [--no-cache]`.

Gateway overhead = request latency − time spent waiting on the provider, measured per request on the server and
read back from the trace store.

| run (50 concurrent streams, 1000 requests) | overhead p50 | **overhead p95** | overhead p99 | success | throughput |
|---|---|---|---|---|---|
| semantic cache on (every request pays exact + vector lookup) | 26.1 ms | **46.9 ms** | 78.8 ms | 1000/1000 | 63 streams/s |
| semantic cache on (repeat run) | 27.7 ms | **47.0 ms** | 60.3 ms | 1000/1000 | 63 streams/s |
| semantic cache off (`X-Tomato-Cache: off`) | 3.3 ms | **10.3 ms** | 33.9 ms | 1000/1000 | 66 streams/s |

## How we got there (each step measured with the same test)

| change | overhead p95 |
|---|---|
| 1 worker, bge-small embeddings on a 4-thread pool, lookup + write both embed | 252 ms |
| cache off entirely (baseline for the rest of the gateway) | 30 ms |
| one embedding per request + 25 ms lookup budget | 110 ms (every lookup timed out: GIL contention from embedding threads) |
| cache writes moved to the async worker, embeddings in a process pool | 98–111 ms (single event loop saturated: admit p95 47 ms) |
| 4 gateway workers | 64 ms |
| all-MiniLM-L6-v2 (2× faster than bge-small) | 51 ms |
| exact-match tier in Redis before the vector tier; 20 ms lookup budget | **47 ms** |

What this says about scaling: the gateway itself costs ~3 ms (p50) per request. The semantic cache's embedding is
the dominant CPU cost; it has a hard latency budget, so under a burst it degrades to "miss" (hit rate falls)
instead of adding latency. Under this test 4–8% of lookups hit the budget.
