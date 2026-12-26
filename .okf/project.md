---
type: Project
title: Tomato AI Platform
description: Internal OpenAI-compatible LLM gateway for Tomato's 40 product teams, with routing, budgets, caching, guardrails, prompt registry, evals, tracing and a reference refund agent.
tags: [llm, gateway, platform]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: stable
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
- Deploy: `vercel deploy --prod` (runs `python -m tomato.serve`, all services in one process). On a VM: `docker compose up -d --build`.

## Constraints

- Chaos header `X-Tomato-Chaos: fail-provider=<name>` and test hooks `POST /api/eval/team`, `GET /api/eval/providers` must stay exactly as specified (EVAL_HOOKS=1).
- Unknown model names (`auto`) route by team policy.
- Public GitHub repo created after the brief unlocks; commits spread over the 5 days; no secrets in history.

## Current state (2026-12-27)

- **Live**: https://tomato-ai-platform-lake.vercel.app (Vercel Hobby container + Neon free + Upstash free, all Singapore). See [deploy decision](/decisions/deploy-target.md).
- Public repo: https://github.com/Ashwin07Mishra/tomato-ai-platform. 26 tests pass on the mock stack; integration tests also pass against the single container; live end-to-end check done with real models.
- The demo admin login is published in the README on purpose (test logins are a required item).
- Production secrets are in the gitignored `.env.vercel` (admin password, MCP token) and `.env.seedkeys` (team API keys), and on Vercel.
- UI: flat neutral colours with tomato red; the user does not want purple or gradients.
- No Anthropic adapter.

## Next steps

1. Submitted on the AccioJob page on 2026-12-27 (links locked). The user still has to take the 20-minute AI walkthrough on AccioMatrix within 48 hours of it opening, or the entry is not ranked. The live link must stay up until 31 Jan 2027.
2. Watch the Vercel Hobby quota (4 active CPU-hours a month, shared with the user's other projects).
