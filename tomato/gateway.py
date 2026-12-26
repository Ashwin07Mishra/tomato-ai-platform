"""Data plane: OpenAI-compatible /v1/chat/completions.

Hot path, in order: auth (in-process cache) -> RPM + budget (one Redis Lua call) -> prompt render -> PII redaction
-> blocked topics -> semantic cache -> route -> provider call with retry/fallback/breaker -> response.
The hot path ends at the last byte to the client. Charging, the trace (XADD) and the cache write run after it
as background tasks."""
import asyncio
import json
import random
import secrets
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from . import auth, cache, catalog, db, embed, limits, prompts, providers, settings, traces
from .guardrails import Redactor, StreamRestorer, blocked_topic, check_json, last_user_text, output_schema
from .providers import ProviderError
from .resilience import TTFT_TIMEOUT, AllFailed, breakers, call_with_fallback, candidates, observe_latency, parse_chaos


@asynccontextmanager
async def lifespan(app):
    # The embedding pool's result thread needs the GIL from a busy event loop; the default 5 ms switch interval
    # added up to ~20 ms per embedding under load. 1 ms keeps cache lookups inside their budget.
    sys.setswitchinterval(0.001)
    await db.connect()
    await asyncio.get_running_loop().run_in_executor(None, embed.load)
    yield
    await db.close()


app = FastAPI(title="Tomato AI Gateway", lifespan=lifespan)


def oai_error(status: int, message: str, type_: str, code: str | None = None, headers: dict | None = None, **extra):
    return JSONResponse({"error": {"message": message, "type": type_, "param": None, "code": code, **extra}},
                        status_code=status, headers=headers)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def est_tokens(obj) -> int:
    return max(1, len(json.dumps(obj, ensure_ascii=False)) // 4) if obj else 0


def usage_of(chunk: dict) -> dict | None:
    return chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage")


def completion_to_sse(resp: dict, include_usage: bool):
    """A full completion replayed as SSE (cache hits and schema-validated outputs)."""
    base = {"id": resp["id"], "object": "chat.completion.chunk", "created": resp["created"], "model": resp["model"]}
    for ch in resp["choices"]:
        msg = ch.get("message") or {}
        delta = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **tc} for i, tc in enumerate(msg["tool_calls"])]
        yield "data: " + json.dumps({**base, "choices": [{"index": ch["index"], "delta": delta, "finish_reason": None}]}) + "\n\n"
        yield "data: " + json.dumps({**base, "choices": [{"index": ch["index"], "delta": {}, "finish_reason": ch.get("finish_reason")}]}) + "\n\n"
    if include_usage:
        yield "data: " + json.dumps({**base, "choices": [], "usage": resp.get("usage")}) + "\n\n"
    yield "data: [DONE]\n\n"


async def judge_topic(topic: str, text: str) -> bool:
    """Grey-zone blocked-topic check with the cheapest available model."""
    cands = sorted(catalog.enabled_models(), key=lambda m: m.usd_in + 3 * m.usd_out)[:2]
    body = {"temperature": 0, "max_tokens": 300, "messages": [  # room for reasoning models to think first
        {"role": "system", "content": f"Answer only 'yes' or 'no'. Is the user's message about {topic}?"},
        {"role": "user", "content": text[:2000]}]}
    try:
        res = await asyncio.wait_for(call_with_fallback(cands, lambda m: providers.complete(m, body), set()), 5)
        return "yes" in (res.value["choices"][0]["message"].get("content") or "").lower()
    except Exception:
        return False  # fail open on the grey zone only; keyword and high-similarity matches are already blocked


def upstream_body(body: dict, messages: list[dict], schema: dict | None, model: catalog.Model) -> dict:
    out = {**body, "messages": messages}
    if schema is not None and not model.json_schema:  # emulate json_schema: instruction + json_object mode
        out["response_format"] = {"type": "json_object"}
        out["messages"] = [{"role": "system", "content": "Reply with a single JSON object, no prose, that validates "
                                                         "against this JSON schema:\n" + json.dumps(schema)}] + messages
    return out


async def run_shadow(team: dict, trace_id: str, primary: catalog.Model, primary_resp: dict, primary_ms: float,
                     primary_cost: float, body: dict):
    m = catalog.find(team["shadow_model"])
    if not m or m.id == primary.id:
        return
    t = time.perf_counter()
    out, err, cost = None, None, 0.0
    try:
        resp = await providers.complete(m, body)
        out = resp["choices"][0]["message"].get("content") or json.dumps(resp["choices"][0]["message"].get("tool_calls"))
        u = resp.get("usage") or {}
        cost = m.cost_inr(u.get("prompt_tokens", 0), u.get("completion_tokens", 0))
    except Exception as e:
        err = str(e)[:300]
    ms = (time.perf_counter() - t) * 1000
    p_out = primary_resp["choices"][0]["message"].get("content") or json.dumps(primary_resp["choices"][0]["message"].get("tool_calls"))
    sim = embed.cos(await embed.embed(p_out[:2000]), await embed.embed(out[:2000])) if out else None
    red = Redactor()
    await db.pool.execute(
        """INSERT INTO shadow_results (team_id, trace_id, primary_model, shadow_model, primary_output, shadow_output,
           similarity, primary_ms, shadow_ms, primary_cost, shadow_cost, error) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
        team["id"], uuid.UUID(trace_id), primary.id, m.id, red.text(p_out)[:4000], red.text(out or "")[:4000], sim,
        primary_ms, ms, primary_cost, cost, err)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    t0 = time.perf_counter()
    authz = request.headers.get("authorization", "")
    raw = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
    ctx = await auth.lookup(raw) if raw else None
    if not ctx:
        return oai_error(401, "Invalid or missing API key. Pass it as 'Authorization: Bearer <key>'.", "invalid_request_error", "invalid_api_key")
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except Exception:
        return oai_error(400, "Request body must be a JSON object.", "invalid_request_error", "invalid_json")

    team = ctx["team"]
    stream = bool(body.get("stream"))
    trace = {"id": str(uuid.uuid4()), "ts": now_iso(), "team_id": team["id"], "key_id": ctx["key_id"],
             "session": request.headers.get("x-tomato-session"), "route": str(body.get("model") or "auto"),
             "stream": stream, "attempts": [], "cache": "off", "provider_ms": 0.0}

    def finish(status: int, **kw):
        trace.update(kw, status=status)
        trace["latency_ms"] = (time.perf_counter() - t0) * 1000
        trace["overhead_ms"] = max(0.0, trace["latency_ms"] - (trace.get("provider_ms") or 0))
        traces.emit(trace)

    def fail(status, message, type_, code, headers=None, **extra):
        finish(status, error=f"{code}: {message}"[:500])
        return oai_error(status, message, type_, code, {**(headers or {}), "x-tomato-trace-id": trace["id"]}, **extra)

    # -- budgets and rate limits
    try:
        await limits.admit(ctx)
    except limits.Limited as e:
        return fail(429, e.message, "insufficient_quota" if "budget" in e.code else "rate_limit_error", e.code,
                    {"retry-after": str(e.retry_after), **e.headers})

    # -- prompt registry
    if body.get("prompt"):
        try:
            body, trace["prompt_name"], trace["prompt_version"] = await prompts.apply(team["id"], body)
        except prompts.PromptError as e:
            return fail(400, str(e), "invalid_request_error", "prompt_error")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return fail(400, "'messages' must be a non-empty array.", "invalid_request_error", "invalid_messages")

    # -- guardrails: PII never reaches the provider or the trace store
    red = Redactor()
    safe = red.messages(messages)
    trace["pii"] = dict(red.counts) or None
    trace["request"] = safe[-20:]
    text = last_user_text(safe)
    use_cache = team["cache_enabled"] and request.headers.get("x-tomato-cache", "").lower() not in ("off", "no", "0", "bypass")
    cacheable = use_cache and bool(text) and cache.eligible(body, safe, red.found)
    # one embedding per request, shared by the topic policy, the semantic cache and the (async) cache write
    vec = asyncio.ensure_future(embed.embed(text[:2000])) if text and team["blocked_topics"] else None
    if team["blocked_topics"]:
        topic, how = await blocked_topic(team["blocked_topics"], text, vec, judge_topic)
        if topic:
            return fail(400, f"This request touches a blocked topic for your team: '{topic}'.", "invalid_request_error",
                        "blocked_topic", topic=topic, detection=how)
    schema = output_schema(body)
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    restore = red.found and team["pii_restore"]

    # -- semantic cache (an optimisation, so it gets a latency budget: a slow lookup counts as a miss)
    if cacheable:
        scope_h, guard_s = cache.scope(trace["route"], safe, body), cache.guard(text)
        hit, sim = await cache.lookup_exact(cache.exact_key(team["id"], scope_h, guard_s, text)), 1.0
        if not hit:
            vec = vec or asyncio.ensure_future(embed.embed(text[:2000]))
            try:
                hit, sim = await asyncio.wait_for(cache.lookup(team, scope_h, guard_s, vec), cache.BUDGET_S)
            except asyncio.TimeoutError:
                trace["cache"] = "timeout"
                vec.cancel()  # still queued? drop it: under a burst we shed embedding work instead of queueing it
        trace["cache"] = "hit" if hit else trace["cache"] if trace["cache"] == "timeout" else "miss"
        if hit:
            hit = {**hit, "id": "chatcmpl-" + uuid.uuid4().hex[:24], "created": int(time.time())}
            hit["usage"] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            hdrs = {"x-tomato-trace-id": trace["id"], "x-tomato-cache": "hit", "x-tomato-cache-similarity": f"{sim:.4f}",
                    "x-tomato-model": hit["model"]}
            finish(200, cache_hit=True, model=hit["model"], provider="cache", response=hit["choices"][0]["message"])
            if stream:
                return StreamingResponse(completion_to_sse(hit, include_usage), media_type="text/event-stream", headers=hdrs)
            return JSONResponse(hit, headers=hdrs)
    elif use_cache:
        trace["cache"] = "skip"

    # -- routing
    cands, policy, variant = candidates(team, ctx["routes"], trace["route"], bool(body.get("tools")))
    trace["variant"] = variant
    if not cands:
        return fail(400, f"No enabled model can serve '{trace['route']}' for this team.", "invalid_request_error", "model_not_available")
    chaos = parse_chaos(request.headers.get("x-tomato-chaos"))
    no_fallback = request.headers.get("x-tomato-no-fallback") == "1"

    def headers_for(res, cache_state):
        return {"x-tomato-trace-id": trace["id"], "x-tomato-provider": res.model.provider, "x-tomato-model": res.model.id,
                "x-tomato-policy": policy, "x-tomato-cache": cache_state, "x-tomato-fallback": str(int(res.fallback)),
                "x-tomato-attempts": str(len(res.attempts) + 1)}

    def provider_failed(e: Exception):
        if isinstance(e, AllFailed):
            trace["attempts"] = e.attempts
            if no_fallback and e.last and e.last.status == 429:  # the pinned model's quota, not an outage
                return fail(429, "The pinned model is rate limited by its provider.", "requests", "provider_rate_limited", attempts=e.attempts)
            return fail(503, "All providers failed for this request.", "api_error", "providers_unavailable", attempts=e.attempts)
        # caller error passed through from the provider (400/422)
        return fail(e.status, f"Provider rejected the request: {e.message}", "invalid_request_error", "provider_bad_request")

    # ---------------------------------------------------------------- streaming
    if stream and schema is None:
        async def open_stream(m):
            agen = providers.stream(m, upstream_body(body, safe, None, m))
            t = time.perf_counter()
            try:
                first = await asyncio.wait_for(agen.__anext__(), TTFT_TIMEOUT)
            except StopAsyncIteration:
                raise ProviderError(502, "empty stream") from None
            except asyncio.TimeoutError:
                raise ProviderError(0, f"no first token within {TTFT_TIMEOUT}s") from None
            observe_latency(m, (time.perf_counter() - t) * 1000)
            return first, agen

        try:
            res = await call_with_fallback(cands, open_stream, chaos, no_fallback)
        except (AllFailed, ProviderError) as e:
            return provider_failed(e)
        first, agen = res.value
        m = res.model
        trace.update(provider=m.provider, model=m.id, attempts=res.attempts, fallback=res.fallback,
                     ttft_ms=(time.perf_counter() - t0) * 1000, provider_ms=res.provider_ms)
        restorer = StreamRestorer(red) if restore else None

        async def sse():
            usage, content, tools, finish_reason, error = None, [], {}, None, None
            chunk, wait = first, 0.0
            try:
                while True:
                    if u := usage_of(chunk):
                        usage = u
                    for ch in chunk.get("choices") or []:
                        d = ch.get("delta") or {}
                        if d.get("content"):
                            content.append(d["content"])
                        for tc in d.get("tool_calls") or []:
                            slot = tools.setdefault(tc["index"], {"id": None, "type": "function", "function": {"name": "", "arguments": ""}})
                            slot["id"] = tc.get("id") or slot["id"]
                            f = tc.get("function") or {}
                            slot["function"]["name"] += f.get("name") or ""
                            slot["function"]["arguments"] += f.get("arguments") or ""
                        finish_reason = ch.get("finish_reason") or finish_reason
                    if not include_usage:
                        chunk.pop("usage", None)
                    if chunk.get("choices") or include_usage:
                        yield "data: " + json.dumps(restorer.chunk(chunk) if restorer else chunk, ensure_ascii=False) + "\n\n"
                    t = time.perf_counter()
                    try:
                        chunk = await agen.__anext__()
                    except StopAsyncIteration:
                        break
                    finally:
                        wait += time.perf_counter() - t
                yield "data: [DONE]\n\n"
            except ProviderError as e:  # mid-stream failure: too late to fail over, tell the client
                error = f"mid-stream provider error: {e.message}"
                yield "data: " + json.dumps({"error": {"message": error, "type": "api_error", "code": "provider_stream_error"}}) + "\n\n"
                yield "data: [DONE]\n\n"
            except asyncio.CancelledError:
                error = "client disconnected"
                raise
            finally:
                await agen.aclose()
                msg = {"role": "assistant", "content": "".join(content) or None,
                       "tool_calls": [tools[k] for k in sorted(tools)] or None}
                pt = (usage or {}).get("prompt_tokens") or est_tokens(safe)
                ct = (usage or {}).get("completion_tokens") or est_tokens(msg["content"] or msg["tool_calls"])
                cost = m.cost_inr(pt, ct)
                trace["provider_ms"] = res.provider_ms + wait * 1000
                finish(200 if not error else 499 if error == "client disconnected" else 502, prompt_tokens=pt, completion_tokens=ct, cost_inr=cost, error=error,
                       response={**msg, "content": red.text(msg["content"] or "")}, usage_estimated=usage is None)
                traces.background(limits.charge(team["id"], cost, pt + ct))
                resp = {"id": first.get("id"), "object": "chat.completion", "created": first.get("created"), "model": m.id,
                        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}], "usage": usage}
                if trace["cache"] in ("miss", "timeout") and not error and cache.storable(resp):
                    traces.background(cache.enqueue_store(team, scope_h, guard_s, text, vec, resp))
                if team["shadow_model"] and random.random() < team["shadow_pct"] and not error:
                    traces.background(run_shadow(team, trace["id"], m, resp, trace["provider_ms"], cost, upstream_body(body, safe, None, m)))

        return StreamingResponse(sse(), media_type="text/event-stream", headers=headers_for(res, trace["cache"]))

    # ---------------------------------------------------------------- non-streaming (and any JSON-schema request)
    spent = {"pt": 0, "ct": 0, "cost": 0.0}

    async def do_complete(m, msgs=None):
        t = time.perf_counter()
        r = await providers.complete(m, upstream_body(body, msgs or safe, schema, m))
        observe_latency(m, (time.perf_counter() - t) * 1000)
        u = r.get("usage") or {}
        pt, ct = u.get("prompt_tokens") or est_tokens(msgs or safe), u.get("completion_tokens") or est_tokens(r["choices"][0]["message"])
        spent["pt"] += pt
        spent["ct"] += ct
        spent["cost"] += m.cost_inr(pt, ct)
        return r

    try:
        res = await call_with_fallback(cands, do_complete, chaos, no_fallback)
    except (AllFailed, ProviderError) as e:
        return provider_failed(e)
    resp, m = res.value, res.model
    trace.update(provider=m.provider, model=m.id, attempts=res.attempts, fallback=res.fallback, provider_ms=res.provider_ms)

    if schema is not None:
        msg = resp["choices"][0]["message"]
        clean, errs = check_json(msg.get("content"), schema)
        trace["schema_status"] = "valid"
        if errs:  # one automatic repair attempt, same candidates, the failing model first
            repair = safe + [{"role": "assistant", "content": msg.get("content") or ""},
                             {"role": "user", "content": "Your previous reply was invalid: " + "; ".join(errs) +
                              "\nReturn only the corrected JSON object that validates against the schema. No prose."}]
            try:
                res2 = await call_with_fallback([m] + [c for c in cands if c is not m], lambda mm: do_complete(mm, repair), chaos, no_fallback)
                trace["provider_ms"] += res2.provider_ms
                clean, errs = check_json(res2.value["choices"][0]["message"].get("content"), schema)
                resp, m = res2.value, res2.model
            except (AllFailed, ProviderError):
                pass
            trace["schema_status"] = "repaired" if not errs else "invalid"
        if errs:
            trace.update(prompt_tokens=spent["pt"], completion_tokens=spent["ct"], cost_inr=spent["cost"])
            traces.background(limits.charge(team["id"], spent["cost"], spent["pt"] + spent["ct"]))
            return fail(502, "Model output failed JSON-schema validation after one repair attempt.", "api_error",
                        "schema_validation_failed", validation_errors=errs)
        resp["choices"][0]["message"]["content"] = clean

    # usage reported to the client = what the provider counted, summed over repair calls
    resp["usage"] = {"prompt_tokens": spent["pt"], "completion_tokens": spent["ct"], "total_tokens": spent["pt"] + spent["ct"]}
    out_msg = resp["choices"][0]["message"]
    finish(200, prompt_tokens=spent["pt"], completion_tokens=spent["ct"], cost_inr=spent["cost"],
           response={**out_msg, "content": red.text(out_msg.get("content") or "")})
    traces.background(limits.charge(team["id"], spent["cost"], spent["pt"] + spent["ct"]))
    if trace["cache"] in ("miss", "timeout") and cache.storable(resp):
        traces.background(cache.enqueue_store(team, scope_h, guard_s, text, vec, json.loads(json.dumps(resp))))
    if team["shadow_model"] and random.random() < team["shadow_pct"]:
        traces.background(run_shadow(team, trace["id"], m, resp, trace["provider_ms"], spent["cost"], upstream_body(body, safe, schema, m)))
    if restore:
        resp = red.restore_completion(resp)
    hdrs = headers_for(res, trace["cache"])
    hdrs["x-tomato-cost-inr"] = f"{spent['cost']:.6f}"
    if trace.get("schema_status"):
        hdrs["x-tomato-schema"] = trace["schema_status"]
    if stream:
        return StreamingResponse(completion_to_sse(resp, include_usage), media_type="text/event-stream", headers=hdrs)
    return JSONResponse(resp, headers=hdrs)


@app.get("/v1/models")
async def list_models():
    return {"object": "list", "data": [{"id": m.id, "object": "model", "owned_by": m.provider} for m in catalog.enabled_models()]
            + [{"id": "auto", "object": "model", "owned_by": "tomato"}]}


@app.post("/v1/feedback")
async def feedback(request: Request):
    """Online metric for A/B routing: {"trace_id": "...", "score": 1|0}."""
    authz = request.headers.get("authorization", "")
    if not await auth.lookup(authz[7:].strip() if authz.lower().startswith("bearer ") else ""):
        return oai_error(401, "Invalid API key.", "invalid_request_error", "invalid_api_key")
    b = await request.json()
    await db.pool.execute("INSERT INTO feedback (trace_id, score) VALUES ($1,$2) ON CONFLICT (trace_id) DO UPDATE SET score=$2",
                          uuid.UUID(b["trace_id"]), float(b["score"]))
    return {"ok": True}


@app.get("/healthz")
async def healthz():
    return {"ok": True, "providers": catalog.enabled_providers()}


@app.get("/api/gateway/breakers")
async def breaker_state():
    return {p: breakers[p].snapshot() if p in breakers else {"state": "closed"} for p in catalog.enabled_providers()}


# ---------------------------------------------------------------- test hooks (EVAL_HOOKS=1)

if settings.EVAL_HOOKS:
    @app.post("/api/eval/team")
    async def eval_team(request: Request):
        try:
            b = await request.json()
        except Exception:
            b = {}
        b = b if isinstance(b, dict) else {}
        topics = b.get("blocked_topics") or []
        async with db.pool.acquire() as conn, conn.transaction():
            team_id = await conn.fetchval(
                "INSERT INTO teams (name, rpm, budget_inr, blocked_topics) VALUES ($1,$2,$3,$4) RETURNING id",
                "eval-" + secrets.token_hex(4), b.get("rpm"), b.get("budget_inr"), [str(t) for t in topics])
            key = await auth.create_key(conn, team_id)
        return {"api_key": key, "team_id": team_id}

    @app.get("/api/eval/providers")
    async def eval_providers():
        return {"providers": catalog.enabled_providers()}
