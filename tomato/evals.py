"""Eval runner: background worker that runs queued eval_runs (prompt versions x models x dataset items)
through the gateway, like any other client: pinned model, no fallback, no cache, so the comparison is honest."""
import asyncio
import json
import logging
import re
import time

import httpx

from . import auth, db, prompts, settings

log = logging.getLogger("tomato.evals")
CONCURRENCY = 2      # free-tier providers allow ~15-30 requests/minute per model
RETRIES = 6          # a 429/503 cell waits and retries: evals are background jobs, they can be slow


def _norm(s: str) -> str:
    return re.sub(r"[^\w\s]", "", (s or "").strip().lower()).strip()


async def score(scorer: str, output: str, expected: str, client: httpx.AsyncClient) -> float:
    if scorer == "exact":
        return float(_norm(output) == _norm(expected))
    if scorer == "contains":
        return float(_norm(expected) in _norm(output))
    if scorer.startswith("json_field:"):
        try:
            return float(_norm(str(json.loads(output)[scorer.split(":", 1)[1]])) == _norm(expected))
        except Exception:
            return 0.0
    if scorer == "judge":
        r = await client.post("/v1/chat/completions", json={"model": "auto", "temperature": 0, "max_tokens": 300, "messages": [
            {"role": "system", "content": "You grade answers. Reply only 'yes' or 'no'."},
            {"role": "user", "content": f"Expected answer:\n{expected}\n\nCandidate answer:\n{output}\n\nDoes the candidate match the expected answer in meaning?"}]})
        return float(r.status_code == 200 and "yes" in (r.json()["choices"][0]["message"]["content"] or "").lower())
    raise ValueError(f"unknown scorer {scorer}")


async def run(run_row, client: httpx.AsyncClient):
    rid = run_row["id"]
    ds = await db.pool.fetchrow("SELECT * FROM datasets WHERE id=$1", run_row["dataset_id"])
    items = await db.pool.fetch("SELECT * FROM dataset_items WHERE dataset_id=$1 ORDER BY id", ds["id"])
    versions = {r["version"]: r for r in await db.pool.fetch(
        "SELECT * FROM prompt_versions WHERE prompt_id=$1 AND version = ANY($2)", run_row["prompt_id"], run_row["versions"])}
    done = {(r["version"], r["model"], r["item_id"]) for r in await db.pool.fetch(
        "SELECT version, model, item_id FROM eval_results WHERE run_id=$1", rid)}  # resumed run: keep finished cells
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(v, model, item):
        async with sem:
            out, err, usage, cost = None, None, {}, 0.0
            t = time.perf_counter()
            try:
                vr = versions[v]
                body = {**(vr["params"] or {}), "model": model, "messages": prompts.render(vr["messages"], item["variables"])}
                for attempt in range(RETRIES):
                    t = time.perf_counter()
                    r = await client.post("/v1/chat/completions", json=body, headers={
                        "X-Tomato-No-Fallback": "1", "X-Tomato-Cache": "off", "X-Tomato-Session": f"eval-run-{rid}"})
                    if r.status_code not in (429, 503):
                        break
                    await asyncio.sleep(min(60, 5 * 2 ** attempt))  # provider rate limit or open circuit: back off
                if r.status_code != 200:
                    err = f"{r.status_code}: {r.text[:200]}"
                else:
                    out = r.json()["choices"][0]["message"].get("content") or ""
                    usage = r.json().get("usage") or {}
                    cost = float(r.headers.get("x-tomato-cost-inr", 0))
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:300]
            latency = (time.perf_counter() - t) * 1000
            s = 0.0 if out is None else await score(ds["scorer"], out, item["expected"], client)
            await db.pool.execute(
                """INSERT INTO eval_results (run_id, item_id, version, model, output, score, latency_ms, cost_inr,
                   prompt_tokens, completion_tokens, error) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
                rid, item["id"], v, model, out, s, latency, cost, usage.get("prompt_tokens"), usage.get("completion_tokens"), err)

    await asyncio.gather(*(one(v, m, it) for v in run_row["versions"] for m in run_row["models"] for it in items
                           if (v, m, it["id"]) not in done))


async def heartbeat(rid: int):
    while True:
        await asyncio.sleep(15)
        await db.pool.execute("UPDATE eval_runs SET heartbeat=now() WHERE id=$1", rid)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    await db.connect(max_size=4)
    key = await auth.service_key("platform-evals")
    async with httpx.AsyncClient(base_url=settings.GATEWAY_URL, headers={"Authorization": f"Bearer {key}"}, timeout=120) as client:
        while True:
            row = await db.pool.fetchrow("""UPDATE eval_runs SET status='running', heartbeat=now() WHERE id = (
                                              SELECT id FROM eval_runs WHERE status='queued' OR (status='running'
                                                AND coalesce(heartbeat, created_at) < now() - interval '1 minute') ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1)
                                            RETURNING *""")
            if not row:
                await asyncio.sleep(2)
                continue
            log.info("eval run %s started", row["id"])
            beat = asyncio.create_task(heartbeat(row["id"]))
            try:
                await run(row, client)
                await db.pool.execute("UPDATE eval_runs SET status='done', finished_at=now() WHERE id=$1", row["id"])
            except Exception as e:
                log.exception("eval run %s failed", row["id"])
                await db.pool.execute("UPDATE eval_runs SET status='failed', error=$2, finished_at=now() WHERE id=$1", row["id"], str(e)[:500])
            finally:
                beat.cancel()


if __name__ == "__main__":
    asyncio.run(main())
