---
type: Decision
title: Semantic cache design - scope hash, exact guard, two tiers, latency budget
description: How the cache avoids wrong answers and why it may time out rather than slow requests.
tags: [cache, hot-path]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: stable
---

- Only the last user turn is compared semantically. Everything else (route, system prompt, history, tools, params) goes into a sha256 **scope**, and a **guard** (numbers, quoted strings, negation words) must match exactly. The reason: embeddings score "order 1234" vs "1235" and "cancel" vs "don't cancel" at ~0.9, above any usable threshold.
- Never cached: tool calls, tool-result turns, PII-bearing requests, n>1, temperature≥1, non-`stop` finishes.
- Tiers: Redis exact match (normalised text hash), then pgvector within team+scope+guard. Default threshold 0.92 (MiniLM: paraphrases 0.88–0.97, different intents ≤0.86).
- The vector lookup has a **20 ms budget** (`CACHE_BUDGET_MS`). Over budget it counts as a miss and the queued embedding is cancelled. Cache writes are indexed by the worker (stream `cache_index`), never on the hot path.
- Rejected: racing the cache against the provider call (it bills prompt tokens even on hits), and static model2vec embeddings (word-order blind, so it would serve wrong answers).
