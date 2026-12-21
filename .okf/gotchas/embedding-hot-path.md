---
type: Gotcha
title: Embeddings on the hot path wrecked gateway p95 until moved off the event loop's GIL
description: Thread-pool embeddings stalled the asyncio loop; the fix was process pool + multiple workers + budget + async indexing.
tags: [performance, embeddings, load-test]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: stable
---

Symptom: 50 concurrent streams, gateway overhead p95 252 ms (target < 50).

What did not help on its own: a lookup budget (every lookup timed out yet p95 stayed ~110 ms), or moving embeddings to a process pool (still ~110 ms).

Root causes, found by per-stage timing:
1. One uvicorn event loop saturated by 50 streams (admit step p95 47 ms) → **4 workers**.
2. bge-small takes 19 ms per embedding (17–22 ms under contention for MiniLM) → **MiniLM** (2× faster).
3. The process pool's result thread waits for the GIL behind a busy loop (5 ms switch interval) → `sys.setswitchinterval(0.001)` in the gateway.
4. Cache-write embeddings competed with lookups → writes indexed by the **worker**.

Result: p95 47 ms with the cache on, 10 ms off. Caveat: under that saturating test ~98% of vector lookups still hit the 20 ms budget (laptop runs the generator, mock and DB too). See `loadtest/RESULTS.md`.

Also: never write a performance claim into the docs without querying the traces first (an unmeasured "4–8%" turned out to be ~98%).
