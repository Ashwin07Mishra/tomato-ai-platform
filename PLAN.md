# Build plan: Tomato AI Platform

Brief: [problem-statement.md](problem-statement.md) · Deliverables: [submission-checklist.md](submission-checklist.md)

> **Status (2026-12-21):** steps 1–8 and 10–19 built and tested locally against the mock upstream (24 tests, load test done).
> Step 9 (Anthropic adapter) dropped for now. Step 20: Docker image, compose and Caddy written; image verified. **Blocked on
> the inputs in section 5:** real provider keys, a deploy target, and the go-ahead for the public GitHub repo.

## 1. Stack (decided)

| Concern | Choice | Why |
|---|---|---|
| Language | Python 3.12, FastAPI + uvicorn (uvloop) | Async I/O-bound workload; one language for every service |
| Upstream HTTP | httpx (pooled, HTTP/2 off) | Streaming, per-phase timeouts |
| Control plane DB | Postgres 16 + pgvector | One store for config, cache vectors, traces, evals |
| Limits, counters, breaker probes, queue | Redis 7 (Lua, Streams) | Atomic sliding-window RPM; Streams for the trace queue |
| Embeddings | fastembed `BAAI/bge-small-en-v1.5` (local ONNX, 384-d) | No network hop or cost on the hot path |
| Admin UI | Server-rendered Jinja2 + Chart.js (CDN) | No frontend build step |
| Providers | One OpenAI-compatible adapter (OpenAI, Groq, Gemini, OpenRouter…) + Anthropic adapter + local mock upstream | ≥2 real providers; mock for chaos and load tests |
| Edge | Caddy (TLS + path routing) | One public URL for all services |
| Deploy | docker compose on one VM | Simple, reproducible |

## 2. Services

```
client ──► Caddy ─┬─ /v1/*, /api/eval/*  ► gateway  (data plane, hot path)
                  ├─ /admin, /api/admin  ► control  (control plane + admin UI + dashboard)
                  └─ /agent              ► agent    (refund agent, talks only to gateway)
gateway ──XADD──► Redis Stream "traces" ──► trace-worker ──► Postgres.traces
control ──INSERT eval_run──► Postgres ◄── eval-worker (calls the gateway like any client)
mock-llm: OpenAI-compatible fake upstream (latency/failure injection), used in tests and the load test
```

**Hot path** (gateway, per request): auth (in-process TTL cache) → RPM + budget check (one Redis Lua call) → guardrails (regex PII, blocked topics) → prompt render → semantic cache lookup → route → provider call with retry/fallback/breaker → stream back. **It ends at the last byte to the client.** Usage charging (Redis INCR), the trace (XADD), and the cache write happen after that, as fire-and-forget tasks.

## 3. Phases (5 days)

Each step ends with a runnable check. Commit after every step.

### Day 1: Foundation + gateway (M1, M2)
1. Repo scaffold: `pyproject.toml`, `.env.example`, `.gitignore`, `docker-compose.yml`, `schema.sql`, settings.
2. Model catalog + provider adapters: OpenAI-compatible (stream + tools + `stream_options.include_usage`) and a mock upstream.
3. `POST /v1/chat/completions` (stream and non-stream, tools), `GET /v1/models`, OpenAI-style errors, per-team API keys (sha256-hashed).
4. Test hooks behind `EVAL_HOOKS=1`: `POST /api/eval/team`, `GET /api/eval/providers`.
5. Router: policies `cheapest | fastest | best_quality`; unknown model (e.g. `auto`) → team policy; pinned model → falls back to same-tier models.
6. Resilience: retry with exponential backoff + jitter on 429/5xx/timeout, fallback to next candidate, per-provider circuit breaker (closed → open → half-open), chaos header `X-Tomato-Chaos: fail-provider=<name>`. Stream fallback works up to the first byte (we pre-read the first upstream chunk before committing 200).
   - ✅ Check: pytest against the mock; chaos on each provider still returns 200.

### Day 2: Budgets, limits, guardrails (M3, M5)
7. Per-key RPM (Redis sliding window, Lua), per-team ₹ and token budgets (monthly), clear 429s with `Retry-After` and `x-ratelimit-*` headers. Charge from provider-reported usage.
8. Guardrails: PII redaction (phone, email, Aadhaar, PAN, plus Devanagari digits) before the provider and in traces, with placeholders restored in the client response. Blocked topics: keyword plus embedding similarity, with an LLM check only in the grey zone. JSON-schema validation with one repair retry.
9. Anthropic adapter (OpenAI ⇄ Messages translation, including streamed tool calls).
   - ✅ Check: tests for the RPM 429, the budget 429, redaction (nothing raw reaches the mock upstream or the trace), and schema repair.

### Day 3: Cache + traces + dashboard (M4, M7)
10. Semantic cache: pgvector table, scope = team + model route + hash(system prompt, prior turns, tools, params); embed only the last user turn. Threshold and TTL are configurable per team. Guards: numbers/IDs and negations must match exactly; never cache tool calls, PII-bearing requests, or high-temperature requests. Hit-rate metric.
11. Trace pipeline: XADD (bounded MAXLEN, dropped if Redis is down, never blocks) → worker batch insert.
12. Control plane: admin login, dashboard (p50/p95 latency, error rate, spend by team, cache hit rate, fallback rate), trace explorer.
    - ✅ Check: paraphrase hits; "order 123" vs "order 124" misses; team A never hits team B's cache.

### Day 4: Prompt registry, evals, agent (M6, M8, G1)
13. Prompt registry: versioned templates with `{{variables}}`, labels (`production`, `staging`). Clients reference `prompt: {name, label|version, variables}`. Promote = move the label (picked up within the config TTL, no deploy).
14. Datasets + eval runner: matrix of prompt versions × models, scored by exact/contains/JSON-field/LLM-judge, with a report on accuracy, p50 latency and cost. A Promote button.
15. Refund agent: SQLite mock orders DB, tools (`lookup_order`, `list_customer_orders`, `check_refund_eligibility`, `issue_refund`, `escalate_to_human`), chat UI, `X-Tomato-Session` for grouping traces.
16. Admin UI: teams, keys, budgets, RPM, policies, routes.

### Day 5: Proof + docs (G2, G3, bonus, deploy)
17. Load test: 50 concurrent streams against the mock upstream; report gateway-overhead p95 from traces. Numbers go in the README.
18. Shadow traffic: per-team shadow model plus sample %; comparison report (agreement, latency, cost).
19. Bonus: MCP server (spend/latency/error questions), A/B routing variants with online metrics, Hindi PII.
20. Deploy: Caddy + compose on a VM. Incognito check, secret scan of git history, README (setup, `.env.example`, test logins, feature status, AI usage log), ARCHITECTURE.md (diagram, data model, trade-offs).

## 4. Walkthrough answers (kept up to date while building)
- **Where the hot path ends:** see section 2.
- **Circuit breaker:** per provider, in-process. Opens after 5 consecutive failures or a failure rate ≥50% over the last 20 calls in 60s. Open for 30s (doubling per re-open, max 5m). Half-open lets one probe through; success closes it, failure re-opens it. If every candidate is open, we still try the one whose cooldown ends soonest, so the breaker never turns a possible success into a failure.
- **Cache wrong answers:** strict scope hash, high threshold (0.93), exact match on numbers and negations, no tool calls, TTL, per-team isolation, opt-out header.
- **10x traffic:** see ARCHITECTURE.md (Postgres trace inserts, then the embedding CPU, then provider rate limits).

## 5. Inputs needed from the user
- API keys for at least 2 real providers (Groq and Gemini both have free tiers with OpenAI-compatible endpoints).
- Deploy target (VM / Fly / Railway / Cloudflare Tunnel).
- OK to create the public GitHub repo.
