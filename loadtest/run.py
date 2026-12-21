"""Load test: N concurrent streaming requests through the gateway against the mock upstream.

Gateway overhead (provider time excluded) is measured two ways:
  server: traces.overhead_ms = request latency - time spent waiting on the provider (per request, from the trace store)
  client: TTFT through the gateway minus TTFT calling the mock directly at the same concurrency
Every request has a unique prompt, so each one pays the full miss path: auth, limits, PII scan, embedding,
pgvector lookup, routing, streaming, then charge + trace + cache write.

  uv run python loadtest/run.py --concurrency 50 --requests 1000
"""
import argparse
import asyncio
import os
import statistics
import time
import uuid

import asyncpg
import httpx


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))] if xs else float("nan")


async def stream_once(client, url, headers, body):
    t0 = time.perf_counter()
    ttft = None
    async with client.stream("POST", url, json=body, headers=headers) as r:
        if r.status_code != 200:
            await r.aread()
            return r.status_code, None, None
        async for line in r.aiter_lines():
            if line.startswith("data:") and ttft is None and '"content"' in line and '"content": ""' not in line:
                ttft = (time.perf_counter() - t0) * 1000
    return 200, ttft, (time.perf_counter() - t0) * 1000


async def blast(url, headers, model, concurrency, total, tag):
    results = []
    q = asyncio.Queue()
    for i in range(total):
        q.put_nowait(i)
    limits = httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency * 2)
    async with httpx.AsyncClient(timeout=60, limits=limits) as client:
        async def worker():
            while not q.empty():
                i = q.get_nowait()
                body = {"model": model, "stream": True, "messages": [
                    {"role": "user", "content": f"Load test {tag} #{i} {uuid.uuid4().hex}: summarise the refund policy for late deliveries."}]}
                results.append(await stream_once(client, url, headers, body))
        t0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        wall = time.perf_counter() - t0
    return results, wall


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--mock", default="http://127.0.0.1:9000")
    ap.add_argument("--db", default=os.environ.get("DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5433/tomato"))
    ap.add_argument("--concurrency", type=int, default=50)
    ap.add_argument("--requests", type=int, default=1000)
    ap.add_argument("--no-cache", action="store_true", help="send X-Tomato-Cache: off (skips embedding + vector lookup)")
    a = ap.parse_args()

    async with httpx.AsyncClient() as c:
        r = await c.post(f"{a.gateway}/api/eval/team", json={})
        key, team_id = r.json()["api_key"], r.json()["team_id"]

    # warm-up (connection pools, embedding model, JIT-ish caches)
    await blast(f"{a.gateway}/v1/chat/completions", {"Authorization": f"Bearer {key}"}, "mock-fast", 10, 50, "warm")

    direct, _ = await blast(f"{a.mock}/v1/chat/completions", {}, "mock-fast", a.concurrency, a.requests, "direct")
    hdrs = {"Authorization": f"Bearer {key}", **({"X-Tomato-Cache": "off"} if a.no_cache else {})}
    via, wall = await blast(f"{a.gateway}/v1/chat/completions", hdrs, "mock-fast",
                            a.concurrency, a.requests, "gateway")

    ok = [r for r in via if r[0] == 200]
    d_ttft = [r[1] for r in direct if r[1]]
    g_ttft = [r[1] for r in ok if r[1]]
    await asyncio.sleep(3)  # traces are written asynchronously
    conn = await asyncpg.connect(a.db)
    rows = await conn.fetch("SELECT overhead_ms, latency_ms, provider_ms FROM traces WHERE team_id=$1 AND status=200 AND route='mock-fast' "
                            "ORDER BY ts DESC LIMIT $2", team_id, a.requests)
    await conn.close()
    oh = [r["overhead_ms"] for r in rows]

    print(f"\n### Load test: {a.concurrency} concurrent streams, {a.requests} requests, semantic cache {'off' if a.no_cache else 'on'}\n")
    print(f"- success: {len(ok)}/{len(via)} · throughput: {len(ok) / wall:.0f} streams/s · wall {wall:.1f}s")
    print(f"- traces written: {len(rows)}/{len(ok)}\n")
    print("| metric | p50 | p95 | p99 |\n|---|---|---|---|")
    print(f"| **gateway overhead, server-side (ms)** | {pct(oh, 50):.1f} | **{pct(oh, 95):.1f}** | {pct(oh, 99):.1f} |")
    print(f"| TTFT direct to mock (ms) | {pct(d_ttft, 50):.1f} | {pct(d_ttft, 95):.1f} | {pct(d_ttft, 99):.1f} |")
    print(f"| TTFT through gateway (ms) | {pct(g_ttft, 50):.1f} | {pct(g_ttft, 95):.1f} | {pct(g_ttft, 99):.1f} |")
    print(f"| TTFT added by gateway, client-side (ms) | {pct(g_ttft, 50) - pct(d_ttft, 50):.1f} | {pct(g_ttft, 95) - pct(d_ttft, 95):.1f} | {pct(g_ttft, 99) - pct(d_ttft, 99):.1f} |")
    print(f"| full stream through gateway (ms) | {pct([r[2] for r in ok], 50):.1f} | {pct([r[2] for r in ok], 95):.1f} | {pct([r[2] for r in ok], 99):.1f} |")
    print(f"\nmean overhead {statistics.mean(oh):.1f} ms")


if __name__ == "__main__":
    asyncio.run(main())
