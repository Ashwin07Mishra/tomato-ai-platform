# Architecture

## Diagram

```mermaid
flowchart LR
  subgraph clients
    T[40 product teams<br/>OpenAI SDKs]
    A[Refund agent]
    E[Eval runner]
  end
  C[Caddy<br/>TLS, one URL] --> G
  T --> C
  A -->|OpenAI SDK| C
  E -->|pinned model, no cache| G
  subgraph data plane
    G[Gateway<br/>4 uvicorn workers]
    EP[(embedding processes<br/>MiniLM ONNX)]
    G -.-> EP
  end
  G -->|Lua: RPM + budget<br/>GET exact cache| R[(Redis)]
  G -->|vector lookup| P[(Postgres + pgvector)]
  G ==>|HTTPS, SSE| U1[Groq]
  G ==> U2[Gemini]
  G ==> U3[OpenAI / OpenRouter]
  G -->|XADD traces, cache_index| R
  R -->|XREADGROUP| W[Worker<br/>traces + cache indexing]
  W --> P
  CP[Control plane<br/>admin UI, dashboard] --> P
  CP --> R
  E --> P
  M[MCP server] --> P
```

```
          ┌──────────── hot path (synchronous, per request) ────────────┐
client ──►│ auth ─► RPM+budget ─► prompt ─► PII redact ─► topics ─► cache ─► route ─► provider (retry/fallback/breaker) ─► stream│──► client
          └────────────────────────────────────────────────────────────────┘ last byte sent = end of hot path
                                   after it (background tasks): charge ₹/tokens (Redis INCRBY), XADD trace, XADD cache write
Redis Stream "traces" ──► worker ──► Postgres.traces ──► dashboard / trace explorer / MCP
Redis Stream "cache_index" ──► worker (embeds if needed) ──► pgvector + Redis exact tier
eval_runs (Postgres, SKIP LOCKED queue) ──► eval runner ──► gateway ──► eval_results
```

Services (one Docker image, different commands): `gateway` (data plane), `control` (control plane + admin UI),
`worker` (async pipeline), `evals` (eval runner), `agent` (reference app), `mcp` (MCP server), plus Postgres 16 +
pgvector, Redis 7 and Caddy.

**Live deployment (Vercel).** `tomato/serve.py` runs all of those services in one process behind one port, with the same
path routing as the Caddyfile; Postgres is Neon and Redis is Upstash. Instances are short-lived and there can be several,
so nothing important lives in the process: queues, counters and agent conversations are in Redis, evals are resumable
rows in Postgres, and a gateway response stays open (body already delivered) until its charge, trace and cache writes are
in Redis, because the host may freeze the process afterwards. The background loops run while an instance is awake; work
queued when it sleeps is picked up by the next one.

## Request lifecycle (the hot path)

1. **Auth**: `Authorization: Bearer tmt-…`; sha256(key) is looked up in an in-process TTL cache (10 s), backed by
   Postgres. The TTL is also how config changes (budgets, policies, routes, prompt promotions) reach the gateway
   without a deploy.
2. **Admission**: one Redis Lua script checks the team's monthly ₹ budget, the monthly token budget and the
   key's requests-per-minute (sliding window over a ZSET), and records the request. One round trip, atomic.
3. **Prompt registry**: if the body has `"prompt": {"name", "label"|"version", "variables"}`, the template is
   rendered and prepended; its params (temperature, response_format…) become defaults.
4. **PII redaction**: email, Indian phone (also written in Devanagari digits), Aadhaar, PAN, international phone
   are replaced with stable placeholders (`[PHONE_1]`) in every message and tool-call argument. The provider and
   the trace store only see placeholders. The response to the caller gets the originals back (per-team switch),
   including inside streamed chunks (split placeholders are held back until complete).
5. **Blocked topics**: keyword match, then embedding similarity against each topic; only the grey zone pays
   for a cheap LLM judge.
6. **Semantic cache**: exact tier (Redis) then vector tier (pgvector) under a 20 ms budget (see below).
7. **Route**: candidates ordered by policy; then call with retries, fallback and circuit breakers.
8. **Respond**: SSE streamed chunk by chunk (normalised to OpenAI's schema), or JSON. JSON-schema outputs are
   validated, with one repair retry.

## Routing and resilience

* **Policies**: `cheapest` (input + 3×output price), `fastest` (EWMA of observed time to first token,
  seeded from the catalog), `best_quality` (our quality score, then price). A team has a default policy; a
  **route** (`"model": "support-chat"`) has its own policy, model pool and optional A/B variants.
* **Model resolution**: a route name uses the route. A known model is tried first, then models of the same tier,
  then the rest. **Any unknown name (e.g. `auto`) uses the team policy.**
* **Fallback triggers**: 429, 5xx, timeouts and connection errors, plus 401/403/404 (our misconfiguration;
  another provider can still answer). 400/413/422 are the caller's fault and are returned as is.
* **Retries**: 429 and 5xx except 503 get one retry on the same provider with exponential backoff (100 ms × 2ⁿ + jitter,
  honouring `Retry-After` up to 2 s). A timeout or 503 (overloaded) moves straight to the next candidate.
* **Streaming fallback**: the gateway reads the first upstream chunk *before* sending `200` to the client, so a
  provider failing before its first token is retried elsewhere transparently. After the first byte, a mid-stream
  failure can't be hidden; the client gets an SSE `error` event.
* **Portable tool calls**: Gemini 3 attaches a `thought_signature` to each tool call and rejects a follow-up turn
  without it. If an agent's earlier turn was served by Groq and the next falls back to Gemini (or vice versa), the
  history contains tool calls the new provider never produced. The gateway adds Google's documented placeholder
  signature for Gemini and strips Gemini's `extra_content` for everyone else, so fallback works mid-agent-loop.
* **Chaos**: `X-Tomato-Chaos: fail-provider=groq[,gemini]` makes those providers fail (synthetic 503) for that
  request only, through the same code path as a real failure, so it also feeds the breaker.

### Circuit breaker (per provider, per gateway process)

```
          5 consecutive failures, or ≥50% failures over ≥10 calls in 60 s
 CLOSED ─────────────────────────────────────────────────────────────► OPEN
   ▲                                                                    │ cooldown (30 s, ×2 on each re-open, max 300 s)
   │ probe succeeds                                                     ▼
   └──────────────────────────────── HALF-OPEN ◄────────────────────────┘
                                         │ exactly one probe request is let through
                                         └── probe fails ─► OPEN (cooldown doubled)
```

While open, the provider is skipped (recorded in the trace as `circuit open`). **If every candidate fails and
some were skipped only because their breaker was open, those are tried as a last resort**, so the breaker never
turns a request that could have succeeded into a failure. State is in-process: each replica learns an outage
from its own 5 failures, with no shared-state round trip on the hot path. Live state is at `/api/gateway/breakers`
and on the admin "Providers" page.

## Semantic cache: how it avoids a wrong answer

A cached answer is served only if **all** of these hold:

1. **Same team** (`team_id` in the key and the WHERE clause): no cross-team leakage.
2. **Same scope**: sha256 over the requested route/model, the system prompt and all previous turns, tools,
   tool_choice, response_format and sampling params. Only the **last user turn** is compared semantically, so a
   follow-up question in a different conversation can't match.
3. **Same guard**: numbers, quoted strings and negation words of the last turn must match **exactly**
   ("refund order 1234" ≠ "order 1235", "cancel my order" ≠ "don't cancel my order"). Embeddings score both of those
   pairs at ~0.9, so the threshold alone would serve them.
4. **Similarity ≥ team threshold** (default 0.92; per team) and **not expired** (TTL per team).
5. **Never cached**: tool-call responses (side effects), turns that answer a tool result, requests containing PII,
   `n>1`, `temperature ≥ 1`, truncated/failed responses, schema-invalid JSON. `X-Tomato-Cache: off` bypasses it.

Two tiers: **exact** (normalised text hash in Redis, no embedding, < 1 ms) then **vector** (pgvector cosine within
the team+scope+guard partition). The vector lookup has a **20 ms budget**: over budget = miss, and the queued
embedding is cancelled, so under a burst the cache sheds work instead of adding latency. **Writes are indexed by the
worker**, never on the hot path. Hit rate = hits / (hits + misses + timeouts) on the dashboard.

## Budgets, limits and accounting

* Usage is the **provider's own token count** (`usage`, requested on streams with
  `stream_options.include_usage`, then stripped again if the client didn't ask for it). Estimated (chars/4) only
  when a provider omits it.
* ₹ cost = tokens × the model's catalog price (USD × `USD_INR`). Spend counters live in Redis (integer
  micro-rupees, per team per month); the trace store has every request's cost as the audit trail.
* 429 bodies are OpenAI-shaped: `rate_limit_exceeded` (with `Retry-After`, `x-ratelimit-*`), `budget_exceeded` /
  `token_budget_exceeded` (type `insufficient_quota`, `Retry-After` = seconds to month end).
* Check-then-charge: a team can overshoot its budget by the requests already in flight when it crosses the line.
  Bounded and visible; reserving an estimate up front would cost a second Redis write per request.

## Observability

Every request produces one trace: team, key, session, route, provider, model, A/B variant, status, error,
attempts (every retry/fallback/open circuit), tokens, ₹, latency, TTFT, provider time, **gateway overhead**
(latency − provider time), cache state, fallback flag, prompt name+version, PII counts, schema status, and the
redacted request and response. The gateway does one `XADD` (bounded `MAXLEN`; if Redis is down the trace is
dropped and the request still succeeds). The worker reads with a consumer group, batch-inserts and acks
(at-least-once, idempotent on the trace id), deletes acked entries, and reclaims pending entries after a crash.
The dashboard (p50/p95 latency, overhead, 5xx error rate, 4xx rejection rate, spend by team and model, cache hit
rate, fallback rate, time series) is SQL over `traces`.

## Prompt registry and evals

`prompts` → `prompt_versions` (immutable, `{{variables}}`, params) → `prompt_labels` (`production`, `staging`
point at a version). **Promote = move the label** (UI button or `POST /api/admin/prompts/{id}/promote`); gateways
pick it up within `CONFIG_TTL` (10 s). Traces record which version served each call, so "which prompt version is
live?" is answered by data, not by asking around.
Eval runs are rows in `eval_runs`, claimed with `FOR UPDATE SKIP LOCKED` by the eval runner, which heartbeats while
running; a run with a stale heartbeat is resumed by any runner and keeps its finished cells. It calls the gateway
like any client, with `X-Tomato-No-Fallback: 1` and `X-Tomato-Cache: off` so each (version × model) cell measures
exactly that model. Scorers: exact, contains, json_field, LLM judge. The report gives accuracy, p50/p95 latency and
₹ per cell, with a Promote button.

## Data model

| table | purpose |
|---|---|
| `teams` | policy, allowed models, RPM, ₹/token budgets, blocked topics, cache settings, PII restore, shadow model |
| `api_keys` | sha256 hash, prefix, per-key RPM override, revoked |
| `routes` | named model aliases per team: policy, model pool, A/B variants |
| `prompts`, `prompt_versions`, `prompt_labels` | registry; labels make promotion a one-row update |
| `datasets`, `dataset_items` | eval inputs (variables) and expected outputs, scorer per dataset |
| `eval_runs`, `eval_results` | job queue + one row per (item, version, model) |
| `cache_entries` | team, scope hash, guard, vector(384), response, expiry |
| `traces` | one row per request (see above), indexed by time, team+time, session |
| `shadow_results` | primary vs shadow output, similarity, latency, cost |
| `feedback` | online score per trace for A/B routing |
| Redis | `agent:{session}` (chat history + that conversation's mock orders DB, 24 h), `rl:{key}` ZSET, `spend:{team}:{yyyymm}`, `tok:{team}:{yyyymm}`, `cx:{team}:{hash}` exact cache, streams `traces`, `cache_index` |

## Trade-offs

| decision | why | cost / ceiling |
|---|---|---|
| Python + FastAPI for the gateway | one language across services; I/O-bound workload | needs multiple worker processes; per-request CPU ~3 ms |
| Config via 10 s in-process TTL cache | zero DB round trips on the hot path; promotion without deploy | changes take up to 10 s; a revoked key works for up to 10 s |
| Breaker state in-process | no shared-state hop per call | each replica needs its own 5 failures to open |
| Postgres for traces | one store, SQL dashboard, joins with teams | ~1–2k inserts/s per worker; ClickHouse past that |
| Local ONNX embeddings | no network hop or per-call cost, works offline | CPU bound; semantic lookups time out under heavy bursts (see load test) |
| Check-then-charge budgets | one Redis call on admission | overshoot bounded by in-flight requests |
| PII restore for the caller | agents keep working with real emails/phones while providers never see them | the gateway holds the mapping in memory for the request's lifetime only |
| Regex PII (no NER) | deterministic, microseconds, covers the required patterns | names and addresses are not redacted |
| Vercel container + Neon + Upstash | free, public, no server to keep alive | cold start after idle; 1 vCPU per instance; monthly free-tier CPU cap; compose on a VM is the always-on option |
| Mock orders DB per conversation | every visitor gets fresh orders inside the 48 h refund window | refunds are not shared between conversations |

## What breaks first at 10× traffic

Today on the test laptop the gateway sustains ~65 streams/s with 4 workers. At 10× (~650 streams/s):

1. **Semantic cache embeddings (CPU)** break first: they already hit the 20 ms budget in the load test.
   *Degrades gracefully*: lookups become misses, latency stays protected, the hit rate drops. Fix: dedicated
   embedding service (own cores or GPU), quantised model, batching.
2. **Provider rate limits**: our own upstream RPM/TPM quotas. The breaker and fallback spread load, but at 10× we
   need per-provider concurrency limits and quota-aware routing, not just failure-aware routing.
3. **Postgres trace inserts** (~650 rows/s with big JSON columns): one worker batch-inserting is fine up to a
   few thousand/s. Beyond that: more workers on the same consumer group, COPY instead of INSERT, partition
   `traces` by day, or move traces to ClickHouse. The queue absorbs bursts meanwhile (bounded MAXLEN).
4. **Gateway CPU**: stateless, so add replicas behind the LB. In-process caches and breakers are already per
   replica by design.
5. **Redis**: one Lua call + a few writes per request ≈ 3–5k ops/s at 10×; a single Redis handles ~100k/s.
   Not a bottleneck until ~100×.
