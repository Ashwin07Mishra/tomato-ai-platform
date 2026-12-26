# 🍅 Tomato AI Platform

An internal LLM gateway for Tomato's product teams. It exposes one OpenAI-compatible API with routing policies,
automatic fallback with retries and circuit breakers, per-team budgets and rate limits, a two-tier semantic
cache, PII redaction, blocked topics, JSON-schema repair, a prompt registry with evals, async tracing with a
dashboard, and a refund-resolution agent that uses all of it.

| Dashboard | Refund agent (via the gateway) |
|---|---|
| ![dashboard](docs/screenshots/ui-dash.png) | ![agent](docs/screenshots/ui-agent.png) |
| **Eval: prompt v1 vs v2 × 2 models** | **Trace: circuit open → fallback, PII redacted** |
| ![eval](docs/screenshots/ui-eval.png) | ![trace](docs/screenshots/ui-trace.png) |

Design, data model and trade-offs: **[ARCHITECTURE.md](ARCHITECTURE.md)**. Build plan: [PLAN.md](PLAN.md).
Load test: [loadtest/RESULTS.md](loadtest/RESULTS.md).

## Live

| what | URL |
|---|---|
| Gateway (OpenAI base URL) | `https://tomato-ai-platform-lake.vercel.app/v1` |
| Admin UI + dashboard | https://tomato-ai-platform-lake.vercel.app/admin |
| Refund agent | https://tomato-ai-platform-lake.vercel.app/agent/ |
| MCP server | `https://tomato-ai-platform-lake.vercel.app/mcp` (Bearer `MCP_TOKEN`) |

### Test logins

| where | login |
|---|---|
| Admin UI | user `admin`, password `JOWRGtC6NQsq20BX` (a throwaway login for this demo, published on purpose). Local default: `admin` / `admin` |
| API keys | create one in Admin → Teams → *Create key*, or with the test hook `POST /api/eval/team` |
| Seeded teams | `customer-support`, `growth-marketing`, `refund-agent`, `data-science` (keys are printed once by `python -m tomato.seed`) |

## Use it

Any OpenAI SDK works; point `base_url` at the gateway.

```python
from openai import OpenAI
client = OpenAI(base_url="https://tomato-ai-platform-lake.vercel.app/v1", api_key="tmt-...")
client.chat.completions.create(model="auto", stream=True, messages=[{"role": "user", "content": "hi"}])
```

```bash
curl https://tomato-ai-platform-lake.vercel.app/v1/chat/completions -H "Authorization: Bearer $KEY" -d '{
  "model": "auto",
  "prompt": {"name": "refund-classifier", "label": "production", "variables": {"complaint": "my naan was missing"}},
  "messages": []
}'
```

`model` can be `auto` or any unknown name (routes by the team's policy), a route name (`support-chat`), or a
catalog model (`llama-3.3-70b-versatile`; tried first, with fallback).

| request header | effect |
|---|---|
| `X-Tomato-Chaos: fail-provider=<name>[,<name>]` | treat those providers as failing for this request |
| `X-Tomato-Cache: off` | bypass the semantic cache |
| `X-Tomato-Session: <id>` | group traces (the agent sends one per conversation) |
| `X-Tomato-No-Fallback: 1` | only the first candidate (used by evals) |

| response header | meaning |
|---|---|
| `x-tomato-trace-id` | open it at `/admin/traces/<id>` |
| `x-tomato-provider`, `x-tomato-model`, `x-tomato-policy` | who served it and why |
| `x-tomato-fallback`, `x-tomato-attempts` | `1` if a fallback happened; number of attempts |
| `x-tomato-cache` | `hit`, `miss`, `timeout` (lookup over budget), `skip` (not eligible), `off` |
| `x-tomato-cost-inr`, `x-tomato-schema` | ₹ cost of the call (non-stream); `valid` / `repaired` |

Other endpoints: `GET /v1/models`, `POST /v1/feedback {"trace_id", "score"}` (A/B online metric),
`GET /api/gateway/breakers`, `GET /healthz`.

**Test hooks** (enabled by `EVAL_HOOKS=1`): `POST /api/eval/team` with optional `{"rpm", "budget_inr", "blocked_topics"}`
returns `{"api_key", "team_id"}`. `GET /api/eval/providers` returns `{"providers": [...]}`.

## Setup

### Vercel (what the live link runs)

One container (`Dockerfile`, `python -m tomato.serve`) runs every service in one process behind one port; Neon Postgres
and Upstash Redis come from the Vercel marketplace. All on free plans, in Singapore.

```bash
vercel link
vercel integration add neon --plan free_v3 -m region=sin1 -e production
vercel integration add upstash/upstash-kv --plan free -m primaryRegion=sin1 -e production
vercel env add GROQ_API_KEY production    # same for GEMINI_API_KEY, ADMIN_PASSWORD, SECRET_KEY, MCP_TOKEN, EVAL_HOOKS=1, PORT=80
vercel deploy --prod
python -m tomato.seed                     # once, with the production DATABASE_URL and REDIS_URL
```

The first request after ~5 idle minutes is a cold start (a few seconds).

### Docker compose (one VM, services separate)

```bash
cp .env.example .env        # set ≥2 provider keys, ADMIN_PASSWORD, SECRET_KEY, POSTGRES_PASSWORD, MCP_TOKEN, DOMAIN
docker compose up -d --build
docker compose logs seed    # prints the seeded teams' API keys once
```

Caddy serves everything on `https://$DOMAIN` (automatic TLS for a real domain). Services: `gateway`, `control`,
`worker`, `evals`, `agent`, `mcp`, `seed` (one-shot), `postgres` (pgvector), `redis`, `caddy`.

### Local dev (no compose)

Needs Docker (for Postgres+pgvector and Redis) and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env               # provider keys
scripts/dev.sh start               # gateway :8000, control :8001/admin, agent :8002
MOCK=1 scripts/dev.sh start        # same, plus the fake upstream as providers "mock" and "mockalt"
OFFLINE=1 scripts/dev.sh start     # only the fake upstream (no keys needed)
scripts/dev.sh stop
```

### Tests

```bash
OFFLINE=1 scripts/dev.sh start     # mock providers only (deterministic), real keys ignored
uv run pytest                      # 26 tests: units + integration against the running stack (mock upstream)
uv run python -m agent.orders      # refund policy self-check
uv run python loadtest/run.py --concurrency 50 --requests 1000
```

Integration tests cover: the OpenAI SDK with streaming and streamed tool calls, unknown model → policy, chaos on
every provider (stream and non-stream), all providers down → 503, 5xx fallback vs 400 passthrough, the RPM 429, the
budget 429, PII never reaching the provider and being restored, keyword and semantic blocked topics, schema repair,
cache exact/semantic hits plus number, negation and team isolation, trace fields, and prompt promotion without a deploy.

## Feature status

| # | requirement | status | notes |
|---|---|---|---|
| M1 | Gateway, streaming, tools, ≥2 providers, per-team keys | ✅ | live on **Groq** (gpt-oss-20b, gpt-oss-120b, qwen3.8-27b) and **Gemini** (3.5-flash-lite, 3.5-flash); tool calls stay portable across providers (Gemini `thought_signature` handling) |
| M2 | Policies, fallback, retries/backoff, circuit breaker, chaos | ✅ | cheapest / fastest (observed EWMA) / best_quality; breaker with half-open probe and last-resort pass |
| M3 | ₹ + token budgets, RPM, clear 429s, accurate accounting | ✅ | provider-reported usage (`include_usage` on streams); Lua admission in one round trip |
| M4 | Semantic cache, threshold + TTL per team, isolation, hit rate | ✅ | exact + vector tiers, scope hash, number/negation guard, 20 ms budget, async indexing |
| M5 | PII redaction (phone, email, Aadhaar, PAN), blocked topics, schema repair | ✅ | redaction before provider and in traces; restore for caller; topics: keyword → embedding → LLM judge in the grey zone |
| M6 | Versioned prompts, datasets, v1 vs v2 × 2 models, promote without deploy | ✅ | real run: **v2 100% on both models** vs v1 80% (gemini-3.5-flash-lite) / 60% (gpt-oss-20b), see `/admin/evals/1` on the live site, with p50 latency and ₹/call per cell |
| M7 | Trace per request, dashboard p50/p95, error rate, spend by team | ✅ | async via Redis Streams; dashboard, trace explorer, per-session view |
| M8 | Refund agent with tools on a mock orders DB through the gateway | ✅ | runs end to end on real models: 5 tools, refund policy in code, its system prompt served from the registry (v2 fixed an under-refund seen in v1, v3 a refund announced before it was issued), traces grouped by session |
| G1 | Admin UI for teams, keys, budgets, policies | ✅ | plus routes, A/B variants, shadow, prompts, datasets, evals |
| G2 | Load test, 50 concurrent streams, overhead p95 < 50 ms | ✅ | **47 ms** p95 with the cache on every request (worst case), **10 ms** with it off; see [results](loadtest/RESULTS.md) for the cache-timeout caveat |
| G3 | Shadow traffic + comparison report | ✅ | live on `growth-marketing`; per-team shadow model and sample rate, off the hot path; report on Admin → Providers · Shadow · A/B |
| Bonus | MCP server | ✅ | 6 tools (spend by team/day, team stats, provider health, errors, prompt versions, budgets); stdio + HTTP |
| Bonus | A/B routing with online metrics | ✅ | live on the `support-ab` route; weighted variants per route; latency, error, ₹ and `/v1/feedback` score per variant |
| Bonus | Hindi PII | ✅ partial | Devanagari digits in phones/Aadhaar; Hindi negations in the cache guard. Names/addresses not detected |
| – | Deployment (live URL) | ✅ | https://tomato-ai-platform-lake.vercel.app on Vercel + Neon + Upstash; compose + Caddy also provided for a VM |
| – | Anthropic native adapter | ✗ not built | every enabled provider uses the OpenAI wire format; the adapter seam is `tomato/providers.py` |

## Repository layout

```
tomato/   gateway.py (data plane) · control.py + templates/ (control plane) · worker.py (trace + cache pipeline)
          evals.py (eval runner) · resilience.py (policies, retries, breaker) · limits.py · cache.py · guardrails.py
          prompts.py · providers.py · catalog.py (models, ₹ prices) · embed.py · mcp_server.py · mock_llm.py · seed.py
          serve.py (all services in one process, for Vercel)
agent/    refund agent: app.py (tool loop via the gateway) · orders.py (SQLite orders DB, one per conversation + refund policy) · index.html
tests/    unit + integration tests       loadtest/  load generator + results       scripts/dev.sh
```

## AI usage log

Built with **Claude Code** (Anthropic's CLI agent; Claude Opus 5.5 for the build, Claude Haiku 5.5 to capture the
brief). The brief and constraints came from me; the agent proposed the stack and design (PLAN.md) and wrote most
of the code. Every feature was checked by running it, not just by reading it. *(Owner: review and extend this log
with your own changes.)*

| when | what the AI did | how it was checked / what I corrected |
|---|---|---|
| Day 1 | Saved the brief and checklist; wrote PLAN.md (stack, services, 5-day phases, walkthrough answers) | reviewed the plan before any code |
| Day 1 | Generated the gateway core: provider adapter, router/breaker, limits Lua, PII redactor, cache, traces | smoke-tested with curl against a mock upstream; 23-test suite |
| Day 1 | Calibrated similarity thresholds by measuring real embedding scores on paraphrase/topic pairs instead of guessing | two test bugs found by the suite (phone canonicalisation, a wrong chaos assertion) were fixed in the tests, not the gateway |
| Day 1 | Control plane, eval runner, seed data, refund agent with a deterministic refund policy (`python -m agent.orders` self-check) | pages checked with curl and Playwright screenshots |
| Day 1 | Load test and performance tuning: p95 overhead 252 ms → 47 ms over six measured iterations (see loadtest/RESULTS.md) | the AI first wrote an unmeasured claim ("4–8% of lookups time out") into the results; checking the traces showed ~98%, and it was corrected |
| Day 1 | MCP server (SDK 2.x API), Dockerfile, compose, Caddy, docs | MCP tools called through a real MCP client; the image was built and the gateway container served a request |
| Day 1 | Real providers: probed each provider's `/models` (Groq had retired the Llama models; Gemini 2.5 is closed to new users) and picked models that pass a tool-call + streamed-usage probe | the agent broke on Gemini 3 (`thought_signature`); fixed in the gateway so tool calls stay portable across providers |
| Day 1 | Eval runner hit free-tier 429s and opened breakers; added pacing + backoff for background evals | re-ran: 80/80 cells completed |
| Day 1 | Found orphaned processes (forked embedding pools ignoring SIGTERM) serving stale code on port 8000; switched to `spawn` + process-group stop | verified a clean start/stop cycle (18 → 0 processes) |
| Day 1 | UI redesign: sidebar layout, KPI cards, charts, tables, the eval comparison, trace lifecycle, agent chat with tool-step cards | reviewed with Playwright screenshots |
| Day 6 | Deployed to Vercel: single-container entrypoint, and fixes for running several short-lived instances (shared service keys, resumable evals, conversation state in Redis, trace stream trimming) | both test suites run against the multi-process stack and the single container; live end-to-end check with real models, which exposed `gemini-3.5-flash` stalling 20–45 s on the free tier (demoted in the quality ranking) |

Kept with the owner: provider accounts and keys, secrets, the deploy target and the public repo. The Anthropic
adapter was left out rather than shipped untested.
