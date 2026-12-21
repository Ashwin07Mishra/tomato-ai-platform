---
type: Decision
title: Stack - Python/FastAPI, Postgres+pgvector, Redis, local ONNX embeddings
description: Why the platform is one Python codebase on Postgres and Redis, and what was rejected.
tags: [stack, architecture]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: stable
---

- **Python + FastAPI** for all services (one image, different commands). Go was not installed and the workload is I/O-bound; the cost is needing several uvicorn workers (one event loop saturates at ~50 concurrent streams).
- **Postgres + pgvector** for control plane, cache vectors and traces: one store, and the dashboard is plain SQL. ClickHouse for traces is rejected until inserts exceed a few thousand per second.
- **Redis** for the RPM sliding window and budgets (one Lua call), the exact-match cache tier, and Streams as the trace/cache-index queue. Kafka/SQS were rejected as overkill for one VM.
- **Local embeddings (fastembed, all-MiniLM-L6-v2)** instead of a provider embedding API: no network hop or per-call cost. bge-small was tried first; it had better paraphrase separation but was 2× slower, see [embedding performance](/gotchas/embedding-hot-path.md).
- **One OpenAI-compatible adapter** covers OpenAI, Groq, Gemini (OpenAI endpoint) and OpenRouter. The Anthropic native adapter was dropped until a key exists to test it.
- **Config through a 10 s in-process TTL cache** (keys, team settings, routes, prompt labels), so there are no DB reads on the hot path and promotion works without a deploy.
