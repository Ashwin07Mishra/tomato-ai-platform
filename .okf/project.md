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

## Current state (2026-12-21)

- Everything in PLAN.md built and tested locally on the mock upstream: 24 tests pass, load test p95 overhead 47 ms (cache on, worst case) / 10 ms (cache off).
- Not yet run against real providers (no keys in env). Model names in `tomato/catalog.py` (Groq, Gemini, OpenAI) are unverified.
- Anthropic native adapter not built (removed from the catalog).
- No deployment yet; `docker compose` itself not verified locally (compose plugin missing, install was blocked).
- Local git repo has commits; no GitHub remote yet.

## Next steps

1. Get ≥2 provider keys into `.env`; verify model names via each provider's `/models`; run the agent end to end and the v1-vs-v2 eval on real models.
2. Choose a deploy target, deploy with compose + Caddy, fill live URL and admin password in README.
3. Create the public GitHub repo (with the user's OK) and push.
