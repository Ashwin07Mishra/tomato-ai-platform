---
type: Project
title: Tomato AI Platform
description: Internal OpenAI-compatible LLM gateway for Tomato's 40 product teams, with routing, budgets, caching, guardrails, prompt registry, evals, tracing and a reference refund agent.
tags: [llm, gateway, platform]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: draft
---

## Goal

One OpenAI-compatible gateway (`POST /v1/chat/completions`) that all teams call instead of 5 LLM providers directly, proven by a refund-resolution agent running on it. Full brief: [problem statement](../problem-statement.md). Deliverables: [submission checklist](../submission-checklist.md). Build plan: [PLAN.md](../PLAN.md).

## Stack

Python 3.12 + FastAPI/uvicorn (uv-managed), Postgres 16 + pgvector, Redis 7 (Lua limits, Streams queue), fastembed all-MiniLM-L6-v2 (local ONNX), Jinja2 admin UI + Chart.js, Caddy, docker compose. See [stack decision](/decisions/stack.md).

## How to run / test

- Infra containers: `tomato-pg` (pgvector, host port 5433) and `tomato-redis` (host port 6380); `scripts/dev.sh start` creates/starts them.
- `MOCK=1 scripts/dev.sh start` runs everything with the fake upstream as providers `mock`/`mockalt`; `scripts/dev.sh stop`.
- Ports: gateway 8000, control 8001 (`/admin`, local login admin/admin), agent 8002, mock 9000, MCP 8003.
- `uv run pytest` (needs the mock stack running), `uv run python -m agent.orders`, `uv run python loadtest/run.py`.
- Deploy: `docker compose up -d --build` with `.env` from `.env.example`.

## Constraints

- Chaos header `X-Tomato-Chaos: fail-provider=<name>` and test hooks `POST /api/eval/team`, `GET /api/eval/providers` must stay exactly as specified (EVAL_HOOKS=1).
- Unknown model names (`auto`) route by team policy.
- Public GitHub repo created after the brief unlocks; commits spread over the 5 days; no secrets in history.

## Current state (2026-12-21, end of session 2)

- Public repo: https://github.com/Ashwin07Mishra/tomato-ai-platform (pushed; history scanned, no secrets).
- Real providers live locally via `.env` (gitignored): Groq + Gemini. Agent runs end to end; real eval: prompt v2 100% on both models vs v1 85%/65%.
- 25 tests pass in `OFFLINE=1` mode (mock providers only). Load test numbers in `loadtest/RESULTS.md` (from the mock stack).
- UI redesigned (admin console + agent chat); screenshots in `docs/screenshots/`.
- Not deployed; see [deploy decision](/decisions/deploy-target.md). `docker compose` still unverified locally (plugin missing).
- No Anthropic adapter.

## Next steps

1. User picks a host (recommended: Oracle Always Free ARM VM) and gives SSH access; deploy with compose + Caddy (sslip.io domain if none); fill the live URL and admin password in the README.
2. Re-run the load test on the deployed box; spread commits over the remaining days.
