---
type: Decision
title: Deploy target - Vercel container + Neon + Upstash
description: Why the live site runs as one container on Vercel's free plan with marketplace Postgres and Redis, and what was rejected.
tags: [deploy]
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-26T20:00:00Z }
status: stable
---

Needs: ~6 Python services, Postgres+pgvector, Redis, a local ONNX model, SSE, up until 31 Jan 2027, free.

- **Chosen: Vercel Hobby** (user was already logged in). Runs a Dockerfile as a function with 2 GB RAM; Neon and Upstash come from the marketplace on free plans. `tomato/serve.py` puts every service in one process (~350 MB, ~4 s start).
- Rejected Render: 512 MB and 0.1 CPU is too weak for the embedding model; its free Postgres expires after 30 days.
- Rejected Vercel Daemons for the worker: an always-on 512 MB daemon uses the whole 360 GB-hour monthly allowance.
- Oracle Always Free VM (earlier recommendation) stays the always-on fallback with docker compose; it needs a new account.
- AWS: the local credentials were invalid or expired; not pursued.

Consequences: instances are short-lived and can be parallel. See [serverless traps](/gotchas/serverless-instances.md).
