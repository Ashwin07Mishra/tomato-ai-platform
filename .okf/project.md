---
type: Project
title: Tomato AI Platform
description: Internal OpenAI-compatible LLM gateway for Tomato's 40 product teams, with routing, budgets, caching, guardrails, prompt registry, evals and tracing.
tags: [llm, gateway, platform]
generated: { by: claude-code/claude-haiku-5-5, at: 2026-12-21T00:00:00Z }
status: draft
---

## Goal

Build an internal AI platform: an OpenAI-compatible gateway (`POST /v1/chat/completions`) that all 40 teams call instead of 5 LLM providers directly. Then prove it by running a refund-resolution agent through it.

Full brief: [problem statement](../problem-statement.md).

## Stack

Not chosen yet. Brief allows any stack; suggested Go/Node/Python gateway, Postgres control plane, Redis limits and cache, pgvector or Qdrant, ClickHouse/Postgres/OpenSearch traces, and a queue (Redis Streams/Kafka/SQS). At least 2 real LLM providers.

## Constraints

- Hot path is the gateway only; trace writes must be async (queue), never blocking a request.
- Chaos header `X-Tomato-Chaos: fail-provider=<name>` must make the named provider count as failing for that request, and requests must still succeed.
- Test hooks must exist exactly as specified (`POST /api/eval/team`, `GET /api/eval/providers`), enabled by an env flag.
- Unknown model names (e.g. `"model": "auto"`) route by the team's policy.
- GitHub repo must be public and created after the brief unlocks.
- Submission deliverables (public repo with commits across 5 days, no secrets in history, live link working in incognito, README with setup/.env.example/test logins/feature status/AI usage log, ARCHITECTURE.md with diagram/data model/trade-offs, exact endpoint and tool names): tracked in [submission checklist](../submission-checklist.md).

## Current state

- Brief saved. No code yet.

## Next steps

- Decide stack and repo layout.
- Scaffold gateway with OpenAI-compatible endpoint, then routing/fallback, then budgets, cache, guardrails, registry/evals, tracing.
