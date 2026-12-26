"""Control plane: admin UI + dashboard for teams, keys, budgets, policies, routes, prompt registry, datasets, evals, traces."""
import base64
import binascii
import hashlib
import hmac
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import asyncpg
import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BeforeValidator
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth, catalog, db, limits, prompts, settings

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.filters["tojson_pretty"] = lambda v: json.dumps(v, indent=2, ensure_ascii=False, default=str)
templates.env.filters["inr"] = lambda v: f"₹{float(v or 0):,.4f}"
templates.env.filters["ms"] = lambda v: "–" if v is None else f"{float(v):,.0f} ms"
templates.env.filters["pct"] = lambda v: "–" if v is None else f"{float(v) * 100:.1f}%"
POLICIES = ["cheapest", "fastest", "best_quality"]
OptInt = Annotated[int | None, BeforeValidator(lambda v: v or None)]  # filter forms send "" for "all"
PERIODS = {"1h": ("1 hour", "1 minute"), "24h": ("24 hours", "15 minutes"), "7d": ("7 days", "2 hours"), "30d": ("30 days", "1 day")}


@asynccontextmanager
async def lifespan(app):
    await db.connect(max_size=10)
    yield
    await db.close()


app = FastAPI(title="Tomato Control Plane", lifespan=lifespan)


# ---------------------------------------------------------------- auth: signed cookie, or HTTP Basic for scripts

def _sign(v: str) -> str:
    return v + "." + hmac.new(settings.SECRET_KEY.encode(), v.encode(), hashlib.sha256).hexdigest()


def _is_admin(user, pw) -> bool:
    return (hmac.compare_digest(str(user).encode(), settings.ADMIN_USER.encode())
            and hmac.compare_digest(str(pw).encode(), settings.ADMIN_PASSWORD.encode()))


def _logged_in(request: Request) -> bool:
    tok = request.cookies.get("tomato_admin", "")
    if tok and hmac.compare_digest(_sign(tok.rpartition(".")[0]), tok) and float(tok.split("|")[-1].split(".")[0]) > time.time():
        return True
    a = request.headers.get("authorization", "")
    if a.lower().startswith("basic "):
        try:
            user, _, pw = base64.b64decode(a[6:]).decode(errors="ignore").partition(":")
        except binascii.Error:
            return False
        return _is_admin(user, pw)
    return False


@app.middleware("http")
async def require_admin(request: Request, call_next):
    p = request.url.path
    if (p.startswith("/admin") or p.startswith("/api/admin")) and p != "/admin/login" and not _logged_in(request):
        if p.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/admin/login", 303)
    return await call_next(request)


def page(request, name, **ctx):
    return templates.TemplateResponse(request, name, ctx)


def found(row):
    if row is None:
        raise HTTPException(404, "That page or record does not exist.")
    return row


@app.exception_handler(StarletteHTTPException)
@app.exception_handler(RequestValidationError)
@app.exception_handler(asyncpg.IntegrityConstraintViolationError)
@app.exception_handler(asyncpg.DataError)
@app.exception_handler(ValueError)
@app.exception_handler(KeyError)
async def on_error(request: Request, e: Exception):
    code, msg = 400, "Some of the values sent are missing or not valid."
    if isinstance(e, StarletteHTTPException):
        code, msg = e.status_code, e.detail
    elif isinstance(e, asyncpg.UniqueViolationError):
        code, msg = 409, "Something with that name already exists."
    else:
        logging.getLogger("tomato.control").warning("bad request %s: %r", request.url.path, e)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": msg}, status_code=code)
    return templates.TemplateResponse(request, "error.html", {"code": code, "msg": msg}, status_code=code)


@app.get("/")
async def root():
    return RedirectResponse("/admin", 303)


@app.get("/admin/login", response_class=HTMLResponse)
async def login_form(request: Request):
    return page(request, "login.html", error=None)


@app.post("/admin/login")
async def login(request: Request):
    f = await request.form()
    if _is_admin(f.get("username"), f.get("password")):
        r = RedirectResponse("/admin", 303)
        r.set_cookie("tomato_admin", _sign(f"{settings.ADMIN_USER}|{int(time.time()) + 7 * 86400}"), httponly=True, samesite="lax",
                     secure=request.url.scheme == "https")
        return r
    return page(request, "login.html", error="Wrong username or password.")


@app.get("/admin/logout")
async def logout():
    r = RedirectResponse("/admin/login", 303)
    r.delete_cookie("tomato_admin")
    return r


# ---------------------------------------------------------------- dashboard

async def stats(period: str, team_id: int | None = None) -> dict:
    span, bucket = PERIODS.get(period, PERIODS["24h"])
    where = f"ts > now() - interval '{span}'" + (" AND team_id = $1" if team_id else "")
    args = [team_id] if team_id else []
    q = db.pool
    totals = await q.fetchrow(f"""
        SELECT count(*) AS requests,
               avg((status >= 500)::int) AS error_rate,
               avg((status >= 400 AND status < 500)::int) AS reject_rate,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p95,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms) FILTER (WHERE status = 200 AND NOT cache_hit) AS overhead_p95,
               coalesce(sum(cost_inr), 0) AS spend,
               coalesce(sum(prompt_tokens + completion_tokens), 0) AS tokens,
               avg(cache_hit::int) FILTER (WHERE cache IN ('hit', 'miss', 'timeout')) AS hit_rate,
               avg(fallback::int) FILTER (WHERE status = 200) AS fallback_rate
        FROM traces WHERE {where}""", *args)
    by_team = await q.fetch(f"""
        SELECT t.id, t.name, count(*) AS requests, coalesce(sum(tr.cost_inr), 0) AS spend,
               sum(tr.prompt_tokens + tr.completion_tokens) AS tokens, avg((tr.status >= 500)::int) AS error_rate,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY tr.latency_ms) FILTER (WHERE tr.status = 200) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY tr.latency_ms) FILTER (WHERE tr.status = 200) AS p95,
               avg(tr.cache_hit::int) FILTER (WHERE tr.cache IN ('hit','miss','timeout')) AS hit_rate
        FROM traces tr JOIN teams t ON t.id = tr.team_id WHERE {where.replace('ts >', 'tr.ts >').replace('team_id =', 'tr.team_id =')}
        GROUP BY t.id, t.name ORDER BY spend DESC, requests DESC""", *args)
    by_model = await q.fetch(f"""
        SELECT coalesce(provider, '–') AS provider, coalesce(model, '–') AS model, count(*) AS requests,
               coalesce(sum(cost_inr), 0) AS spend, avg((status >= 500)::int) AS error_rate,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p95
        FROM traces WHERE {where} GROUP BY 1, 2 ORDER BY requests DESC""", *args)
    series = await q.fetch(f"""
        SELECT date_bin('{bucket}', ts, TIMESTAMPTZ '2000-01-01') AS t, count(*) AS n,
               avg((status >= 500)::int) AS err,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) FILTER (WHERE status = 200) AS p95,
               coalesce(sum(cost_inr), 0) AS spend
        FROM traces WHERE {where} GROUP BY 1 ORDER BY 1""", *args)
    return {"totals": dict(totals), "by_team": [dict(r) for r in by_team], "by_model": [dict(r) for r in by_model],
            "series": [{"t": r["t"].strftime("%m-%d %H:%M"), "n": r["n"], "err": float(r["err"] or 0),
                        "p50": r["p50"], "p95": r["p95"], "spend": float(r["spend"])} for r in series]}


@app.get("/admin", response_class=HTMLResponse)
async def dashboard(request: Request, period: str = "24h", team: OptInt = None):
    teams = await db.pool.fetch("SELECT id, name FROM teams ORDER BY name LIKE 'eval-%', name")
    return page(request, "dashboard.html", s=await stats(period, team), period=period, periods=list(PERIODS),
                teams=teams, team_id=team)


@app.get("/api/admin/stats")
async def stats_api(period: str = "24h", team: OptInt = None):
    return JSONResponse(json.loads(json.dumps(await stats(period, team), default=str)))


# ---------------------------------------------------------------- teams, keys, routes

def _int(v):
    return int(v) if v not in (None, "") else None


def _float(v):
    return float(v) if v not in (None, "") else None


def _list(v):
    return [x.strip() for x in (v or "").replace("\n", ",").split(",") if x.strip()]


@app.get("/admin/teams", response_class=HTMLResponse)
async def teams_page(request: Request):
    rows = await db.pool.fetch("""
        SELECT t.*, (SELECT count(*) FROM api_keys k WHERE k.team_id = t.id AND NOT k.revoked) AS keys,
               (SELECT count(*) FROM traces tr WHERE tr.team_id = t.id AND tr.ts > now() - interval '24 hours') AS req_24h
        FROM teams t ORDER BY t.name LIKE 'eval-%', t.name""")  # throwaway test-hook teams last
    teams = []
    for r in rows:
        teams.append({**dict(r), **await limits.usage(r["id"])})
    return page(request, "teams.html", teams=teams, policies=POLICIES)


@app.post("/admin/teams")
async def create_team(request: Request):
    f = await request.form()
    tid = await db.pool.fetchval("INSERT INTO teams (name, policy) VALUES ($1, $2) RETURNING id", f["name"].strip(), f.get("policy", "cheapest"))
    return RedirectResponse(f"/admin/teams/{tid}", 303)


async def _team_ctx(team_id: int) -> dict:
    team = found(await db.pool.fetchrow("SELECT * FROM teams WHERE id=$1", team_id))
    keys = await db.pool.fetch("SELECT * FROM api_keys WHERE team_id=$1 ORDER BY revoked, id DESC", team_id)
    routes = await db.pool.fetch("SELECT * FROM routes WHERE team_id=$1 ORDER BY name", team_id)
    return {"team": team, "keys": keys, "routes": routes, "usage": await limits.usage(team_id), "policies": POLICIES,
            "models": catalog.enabled_models(), "new_key": None}


@app.get("/admin/teams/{team_id}", response_class=HTMLResponse)
async def team_page(request: Request, team_id: int):
    return page(request, "team.html", **await _team_ctx(team_id))


@app.post("/admin/teams/{team_id}")
async def update_team(request: Request, team_id: int):
    f = await request.form()
    await db.pool.execute(
        """UPDATE teams SET policy=$2, rpm=$3, budget_inr=$4, budget_tokens=$5, blocked_topics=$6, cache_enabled=$7,
           cache_threshold=$8, cache_ttl_s=$9, pii_restore=$10, shadow_model=$11, shadow_pct=$12, allowed_models=$13 WHERE id=$1""",
        team_id, f["policy"], _int(f.get("rpm")), _float(f.get("budget_inr")), _int(f.get("budget_tokens")), _list(f.get("blocked_topics")),
        f.get("cache_enabled") == "on", float(f.get("cache_threshold") or 0.93), int(f.get("cache_ttl_s") or 3600),
        f.get("pii_restore") == "on", f.get("shadow_model") or None, float(f.get("shadow_pct") or 0),
        f.getlist("allowed_models") or None)
    return RedirectResponse(f"/admin/teams/{team_id}", 303)


@app.post("/admin/teams/{team_id}/keys", response_class=HTMLResponse)
async def create_key(request: Request, team_id: int):
    f = await request.form()
    async with db.pool.acquire() as conn:
        raw = await auth.create_key(conn, team_id, f.get("name") or "default", _int(f.get("rpm")))
    ctx = await _team_ctx(team_id)
    ctx["new_key"] = raw  # shown once, only the hash is stored
    return page(request, "team.html", **ctx)


@app.post("/admin/keys/{key_id}/revoke")
async def revoke_key(key_id: int):
    tid = await db.pool.fetchval("UPDATE api_keys SET revoked=true WHERE id=$1 RETURNING team_id", key_id)
    return RedirectResponse(f"/admin/teams/{tid}", 303)


@app.post("/admin/teams/{team_id}/routes")
async def upsert_route(request: Request, team_id: int):
    f = await request.form()
    variants = None
    if (f.get("variants") or "").strip():  # "model-a:50, model-b:50"
        variants = [{"model": v.split(":")[0].strip(), "weight": float(v.split(":")[1]) if ":" in v else 1}
                    for v in _list(f["variants"])]
    await db.pool.execute(
        """INSERT INTO routes (team_id, name, policy, models, variants) VALUES ($1,$2,$3,$4,$5)
           ON CONFLICT (team_id, name) DO UPDATE SET policy=$3, models=$4, variants=$5""",
        team_id, f["name"].strip(), f["policy"], _list(f.get("models")) or None, variants)
    return RedirectResponse(f"/admin/teams/{team_id}", 303)


@app.post("/admin/routes/{route_id}/delete")
async def delete_route(route_id: int):
    tid = await db.pool.fetchval("DELETE FROM routes WHERE id=$1 RETURNING team_id", route_id)
    return RedirectResponse(f"/admin/teams/{tid}", 303)


# ---------------------------------------------------------------- prompt registry

@app.get("/admin/prompts", response_class=HTMLResponse)
async def prompts_page(request: Request):
    rows = await db.pool.fetch("""
        SELECT p.*, t.name AS team, (SELECT max(version) FROM prompt_versions v WHERE v.prompt_id = p.id) AS latest,
               (SELECT version FROM prompt_labels l WHERE l.prompt_id = p.id AND l.label = 'production') AS production
        FROM prompts p JOIN teams t ON t.id = p.team_id ORDER BY t.name, p.name""")
    teams = await db.pool.fetch("SELECT id, name FROM teams ORDER BY name LIKE 'eval-%', name")
    return page(request, "prompts.html", prompts=rows, teams=teams)


@app.post("/admin/prompts")
async def create_prompt(request: Request):
    f = await request.form()
    pid = await db.pool.fetchval("INSERT INTO prompts (team_id, name, description) VALUES ($1,$2,$3) RETURNING id",
                                 int(f["team_id"]), f["name"].strip(), f.get("description", ""))
    return RedirectResponse(f"/admin/prompts/{pid}", 303)


@app.get("/admin/prompts/{pid}", response_class=HTMLResponse)
async def prompt_page(request: Request, pid: int):
    p = found(await db.pool.fetchrow("SELECT p.*, t.name AS team FROM prompts p JOIN teams t ON t.id=p.team_id WHERE p.id=$1", pid))
    versions = await db.pool.fetch("SELECT * FROM prompt_versions WHERE prompt_id=$1 ORDER BY version DESC", pid)
    labels = {r["label"]: r["version"] for r in await db.pool.fetch("SELECT * FROM prompt_labels WHERE prompt_id=$1", pid)}
    datasets = await db.pool.fetch("SELECT * FROM datasets WHERE team_id=$1 ORDER BY name", p["team_id"])
    runs = await db.pool.fetch("""SELECT r.*, d.name AS dataset FROM eval_runs r JOIN datasets d ON d.id=r.dataset_id
                                  WHERE r.prompt_id=$1 ORDER BY r.id DESC LIMIT 20""", pid)
    usage = await db.pool.fetch("""SELECT prompt_version, count(*) AS n, max(ts) AS last FROM traces
                                   WHERE prompt_name=$1 AND team_id=$2 AND ts > now() - interval '7 days' GROUP BY 1 ORDER BY 1""",
                                p["name"], p["team_id"])
    return page(request, "prompt.html", p=p, versions=versions, labels=labels, datasets=datasets, runs=runs,
                models=catalog.enabled_models(), usage=usage)


@app.post("/admin/prompts/{pid}/versions")
async def create_version(request: Request, pid: int):
    f = await request.form()
    messages = [{"role": r, "content": f[r].strip()} for r in ("system", "user") if (f.get(r) or "").strip()]
    params = json.loads(f.get("params") or "{}")
    await db.pool.execute(
        """INSERT INTO prompt_versions (prompt_id, version, messages, variables, params, note)
           VALUES ($1, (SELECT coalesce(max(version), 0) + 1 FROM prompt_versions WHERE prompt_id=$1), $2, $3, $4, $5)""",
        pid, messages, prompts.variables_of(messages), params, f.get("note", ""))
    return RedirectResponse(f"/admin/prompts/{pid}", 303)


async def promote(pid: int, version: int, label: str = "production"):
    await db.pool.execute("""INSERT INTO prompt_labels (prompt_id, label, version) VALUES ($1,$2,$3)
                             ON CONFLICT (prompt_id, label) DO UPDATE SET version=$3, updated_at=now()""", pid, label, version)


@app.post("/admin/prompts/{pid}/promote")
async def promote_form(request: Request, pid: int):
    f = await request.form()
    await promote(pid, int(f["version"]), f.get("label") or "production")
    return RedirectResponse(f.get("back") or f"/admin/prompts/{pid}", 303)


@app.post("/api/admin/prompts/{pid}/promote")
async def promote_api(pid: int, request: Request):
    b = await request.json()
    await promote(pid, int(b["version"]), b.get("label", "production"))
    return {"ok": True, "prompt_id": pid, "label": b.get("label", "production"), "version": int(b["version"]),
            "live_within_s": settings.CONFIG_TTL}


# ---------------------------------------------------------------- datasets and evals

@app.get("/admin/datasets", response_class=HTMLResponse)
async def datasets_page(request: Request):
    rows = await db.pool.fetch("""SELECT d.*, t.name AS team, (SELECT count(*) FROM dataset_items i WHERE i.dataset_id=d.id) AS items
                                  FROM datasets d JOIN teams t ON t.id=d.team_id ORDER BY t.name, d.name""")
    items = {r["id"]: await db.pool.fetch("SELECT * FROM dataset_items WHERE dataset_id=$1 ORDER BY id LIMIT 100", r["id"]) for r in rows}
    teams = await db.pool.fetch("SELECT id, name FROM teams ORDER BY name LIKE 'eval-%', name")
    return page(request, "datasets.html", datasets=rows, items=items, teams=teams)


@app.post("/admin/datasets")
async def create_dataset(request: Request):
    f = await request.form()
    lines = [json.loads(line) for line in (f.get("items") or "").splitlines() if line.strip()]
    async with db.pool.acquire() as conn, conn.transaction():
        did = await conn.fetchval("INSERT INTO datasets (team_id, name, scorer) VALUES ($1,$2,$3) RETURNING id",
                                  int(f["team_id"]), f["name"].strip(), f.get("scorer") or "exact")
        await conn.executemany("INSERT INTO dataset_items (dataset_id, variables, expected) VALUES ($1,$2,$3)",
                               [(did, x["variables"], str(x["expected"])) for x in lines])
    return RedirectResponse("/admin/datasets", 303)


@app.post("/admin/prompts/{pid}/evals")
async def launch_eval(request: Request, pid: int):
    f = await request.form()
    versions = [int(v) for v in f.getlist("versions")]
    models = f.getlist("models")
    if not versions or not models:
        return HTMLResponse("Pick at least one version and one model.", status_code=400)
    rid = await db.pool.fetchval("INSERT INTO eval_runs (prompt_id, dataset_id, versions, models) VALUES ($1,$2,$3,$4) RETURNING id",
                                 pid, int(f["dataset_id"]), versions, models)
    return RedirectResponse(f"/admin/evals/{rid}", 303)


async def eval_report(rid: int) -> dict:
    run = await db.pool.fetchrow("""SELECT r.*, p.name AS prompt, p.id AS pid, d.name AS dataset, d.scorer,
                                           (SELECT count(*) FROM dataset_items i WHERE i.dataset_id = r.dataset_id) AS n_items
                                    FROM eval_runs r JOIN prompts p ON p.id=r.prompt_id JOIN datasets d ON d.id=r.dataset_id WHERE r.id=$1""", rid)
    summary = await db.pool.fetch("""
        SELECT version, model, count(*) AS n, avg(score) AS accuracy,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY latency_ms) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms) AS p95,
               avg(cost_inr) AS avg_cost, sum(cost_inr) AS total_cost, count(error) AS errors
        FROM eval_results WHERE run_id=$1 GROUP BY version, model ORDER BY accuracy DESC NULLS LAST, avg_cost""", rid)
    return {"run": found(run), "summary": summary}


@app.get("/admin/evals/{rid}", response_class=HTMLResponse)
async def eval_page(request: Request, rid: int):
    rep = await eval_report(rid)
    results = await db.pool.fetch("""SELECT r.*, i.variables, i.expected FROM eval_results r JOIN dataset_items i ON i.id=r.item_id
                                     WHERE r.run_id=$1 ORDER BY r.item_id, r.version, r.model""", rid)
    by_item: dict = {}
    for r in results:
        by_item.setdefault(r["item_id"], {"variables": r["variables"], "expected": r["expected"], "cells": {}})["cells"][(r["version"], r["model"])] = r
    combos = [(v, m) for v in rep["run"]["versions"] for m in rep["run"]["models"]]
    return page(request, "eval.html", **rep, by_item=by_item, combos=combos)


@app.get("/api/admin/evals/{rid}")
async def eval_api(rid: int):
    rep = await eval_report(rid)
    return JSONResponse(json.loads(json.dumps({"run": dict(rep["run"]), "summary": [dict(r) for r in rep["summary"]]}, default=str)))


# ---------------------------------------------------------------- traces

@app.get("/admin/traces", response_class=HTMLResponse)
async def traces_page(request: Request, team: OptInt = None, session: str | None = None, status: str | None = None,
                      provider: str | None = None, limit: int = 100):
    conds, args = [], []
    for col, val in (("team_id", team), ("session", session), ("provider", provider)):
        if val:
            args.append(val)
            conds.append(f"tr.{col} = ${len(args)}")
    if status == "error":
        conds.append("tr.status >= 400")
    elif status == "ok":
        conds.append("tr.status < 400")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    rows = await db.pool.fetch(f"""SELECT tr.id, tr.ts, tr.status, tr.route, tr.provider, tr.model, tr.stream, tr.latency_ms,
                                          tr.overhead_ms, tr.prompt_tokens, tr.completion_tokens, tr.cost_inr, tr.cache, tr.fallback,
                                          tr.session, tr.prompt_name, tr.prompt_version, tr.error, tr.pii, t.name AS team
                                   FROM traces tr LEFT JOIN teams t ON t.id=tr.team_id {where} ORDER BY tr.ts DESC LIMIT {min(limit, 500)}""", *args)
    teams = await db.pool.fetch("SELECT id, name FROM teams ORDER BY name LIKE 'eval-%', name")
    return page(request, "traces.html", rows=rows, teams=teams, f={"team": team, "session": session, "status": status, "provider": provider})


@app.get("/admin/traces/{tid}", response_class=HTMLResponse)
async def trace_page(request: Request, tid: uuid.UUID):
    row = await db.pool.fetchrow("SELECT tr.*, t.name AS team FROM traces tr LEFT JOIN teams t ON t.id=tr.team_id WHERE tr.id=$1", tid)
    return page(request, "trace.html", t=found(row))


# ---------------------------------------------------------------- providers, shadow traffic, A/B

@app.get("/admin/insights", response_class=HTMLResponse)
async def insights(request: Request):
    try:
        async with httpx.AsyncClient(timeout=2) as c:  # async: in the single-container build the gateway is this same event loop
            breakers = (await c.get(f"{settings.GATEWAY_URL}/api/gateway/breakers")).json()
    except Exception as e:
        breakers = {"error": str(e)}
    shadow = await db.pool.fetch("""
        SELECT t.name AS team, s.primary_model, s.shadow_model, count(*) AS n, avg(s.similarity) AS similarity,
               avg((s.similarity >= 0.85)::int) AS agreement,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY s.primary_ms) AS primary_p50,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY s.shadow_ms) AS shadow_p50,
               sum(s.primary_cost) AS primary_cost, sum(s.shadow_cost) AS shadow_cost, count(s.error) AS errors
        FROM shadow_results s JOIN teams t ON t.id = s.team_id WHERE s.ts > now() - interval '7 days'
        GROUP BY 1, 2, 3 ORDER BY 1""")
    shadow_samples = await db.pool.fetch("SELECT * FROM shadow_results ORDER BY ts DESC LIMIT 10")
    ab = await db.pool.fetch("""
        SELECT t.name AS team, tr.route, tr.variant, tr.model, count(*) AS n,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY tr.latency_ms) FILTER (WHERE tr.status=200) AS p50,
               avg((tr.status >= 500)::int) AS error_rate, avg(tr.cost_inr) AS avg_cost,
               avg(f.score) AS feedback, count(f.score) AS feedback_n
        FROM traces tr JOIN teams t ON t.id = tr.team_id LEFT JOIN feedback f ON f.trace_id = tr.id
        WHERE tr.variant IS NOT NULL AND tr.ts > now() - interval '7 days'
        GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3""")
    return page(request, "insights.html", breakers=breakers, shadow=shadow, shadow_samples=shadow_samples, ab=ab,
                models=catalog.enabled_models(), all_models=catalog.MODELS, enabled=set(catalog.enabled_providers()))
