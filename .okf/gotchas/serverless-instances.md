---
type: Gotcha
title: Assumptions that broke on short-lived, parallel instances
description: What had to change for Vercel, plus the Gemini stall, the Neon URL and the local DNS problem.
tags: [deploy, vercel, neon, upstash]
generated: { by: claude-code/claude-opus-5-6, at: 2026-12-26T20:00:00Z }
status: stable
---

- Service API keys were rotated on every start, so a second instance revoked the first one's key. Now derived from `SECRET_KEY`.
- The eval runner reset `running` runs on start. Now a heartbeat marks stale runs and they resume, keeping finished cells. Evals only progress while an instance is awake: keep the eval page open.
- The process may freeze after a response, so `serve.py` holds the response open until background writes reach Redis.
- Use Neon's **unpooled** URL: pgbouncer breaks asyncpg prepared statements and advisory locks.
- The user's laptop DNS does not resolve `*.neon.tech`; to run something against production locally, resolve through 1.1.1.1 (DoH) and keep the hostname for SNI.
- `gemini-3.5-flash` on the free tier stalls 20-45 s or returns 429, so it is ranked below gpt-oss-120b for best_quality.
- A pinned model's upstream 429 was reported as our 503 and inflated the error rate; it is now a 429 `provider_rate_limited`.
- The laptop disk is nearly full (about 1.6 GB free); image builds can make Postgres fail with "No space left on device".

## Never call your own server with a blocking client

In the single-container build the admin pages and the gateway share one event loop. `/admin/insights` used sync
`httpx.get` on the gateway, so it could never be answered: the panel said "timed out" and the whole site froze for 2 s.
Use `httpx.AsyncClient` for any self-call. It worked in the multi-process stack, so only the live site showed it.
