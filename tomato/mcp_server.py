"""MCP server over the platform: ask "which team spent the most yesterday?" from any MCP client.
Read-only. Run:  python -m tomato.mcp_server            (stdio, for Claude Desktop / Claude Code)
                 python -m tomato.mcp_server --http     (streamable HTTP on :8003/mcp, needs MCP_TOKEN as a Bearer token)"""
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

import asyncpg
from mcp.server.mcpserver import MCPServer

from . import settings

server = MCPServer("tomato-platform", instructions=(
    "Analytics over Tomato's LLM gateway: spend, latency, errors, cache and fallbacks per team, provider health, "
    "prompt versions. Money is in Indian rupees (INR). Dates are UTC."))
_pool: asyncpg.Pool | None = None


async def q(sql: str, *args) -> list[dict]:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(settings.DATABASE_URL, min_size=1, max_size=4)
    return json.loads(json.dumps([dict(r) for r in await _pool.fetch(sql, *args)], default=str))


def _day_range(day: str) -> tuple[datetime, datetime]:
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if day in ("today", ""):
        start = today
    elif day == "yesterday":
        start = today - timedelta(days=1)
    else:
        start = datetime.combine(date.fromisoformat(day), datetime.min.time(), tzinfo=timezone.utc)
    return start, start + timedelta(days=1)


@server.tool(description="Spend, tokens and requests per team for one UTC day ('yesterday', 'today' or YYYY-MM-DD), most expensive first.")
async def spend_by_team(day: str = "yesterday") -> dict:
    start, end = _day_range(day)
    rows = await q("""SELECT t.name AS team, count(*) AS requests, round(sum(tr.cost_inr)::numeric, 4) AS spend_inr,
                             sum(tr.prompt_tokens + tr.completion_tokens) AS tokens
                      FROM traces tr JOIN teams t ON t.id = tr.team_id WHERE tr.ts >= $1 AND tr.ts < $2
                      GROUP BY t.name ORDER BY spend_inr DESC NULLS LAST""", start, end)
    return {"day": start.date().isoformat(), "teams": rows, "top_spender": rows[0]["team"] if rows else None}


@server.tool(description="Latency (p50/p95), error rate, spend, cache hit rate and fallback rate for a team (or all teams) over the last N hours.")
async def team_stats(team: str | None = None, hours: int = 24) -> list[dict]:
    return await q("""SELECT t.name AS team, count(*) AS requests,
                             round(percentile_cont(0.5) WITHIN GROUP (ORDER BY tr.latency_ms)::numeric, 1) AS p50_ms,
                             round(percentile_cont(0.95) WITHIN GROUP (ORDER BY tr.latency_ms)::numeric, 1) AS p95_ms,
                             round(avg((tr.status >= 500)::int)::numeric, 4) AS error_rate,
                             round(avg((tr.status = 429)::int)::numeric, 4) AS rate_limited_share,
                             round(sum(tr.cost_inr)::numeric, 4) AS spend_inr,
                             round((avg(tr.cache_hit::int) FILTER (WHERE tr.cache IN ('hit','miss','timeout')))::numeric, 4) AS cache_hit_rate,
                             round(avg(tr.fallback::int)::numeric, 4) AS fallback_rate
                      FROM traces tr JOIN teams t ON t.id = tr.team_id
                      WHERE tr.ts > now() - make_interval(hours => $1) AND ($2::text IS NULL OR t.name = $2)
                      GROUP BY t.name ORDER BY requests DESC""", hours, team)


@server.tool(description="Per provider/model: requests, error rate, p95 latency and how often it was a fallback target, last N hours.")
async def provider_health(hours: int = 1) -> list[dict]:
    return await q("""SELECT provider, model, count(*) AS requests, round(avg((status >= 500)::int)::numeric, 4) AS error_rate,
                             round(percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)::numeric, 1) AS p95_ms,
                             sum(fallback::int) AS served_as_fallback
                      FROM traces WHERE ts > now() - make_interval(hours => $1) AND provider IS NOT NULL
                      GROUP BY 1, 2 ORDER BY requests DESC""", hours)


@server.tool(description="Most recent failed requests (status >= 400), optionally for one team.")
async def recent_errors(team: str | None = None, limit: int = 20) -> list[dict]:
    return await q("""SELECT tr.ts, t.name AS team, tr.status, tr.route, tr.provider, tr.error, tr.attempts
                      FROM traces tr JOIN teams t ON t.id = tr.team_id
                      WHERE tr.status >= 400 AND ($1::text IS NULL OR t.name = $1) ORDER BY tr.ts DESC LIMIT $2""", team, min(limit, 100))


@server.tool(description="Prompts in the registry with their live (production) version and traffic per version in the last 7 days.")
async def prompt_versions(team: str | None = None) -> list[dict]:
    return await q("""SELECT t.name AS team, p.name AS prompt, l.version AS production_version,
                             (SELECT max(version) FROM prompt_versions v WHERE v.prompt_id = p.id) AS latest_version,
                             (SELECT json_object_agg(prompt_version, n) FROM (SELECT prompt_version, count(*) n FROM traces
                               WHERE prompt_name = p.name AND team_id = p.team_id AND ts > now() - interval '7 days' GROUP BY 1) x) AS calls_by_version
                      FROM prompts p JOIN teams t ON t.id = p.team_id
                      LEFT JOIN prompt_labels l ON l.prompt_id = p.id AND l.label = 'production'
                      WHERE $1::text IS NULL OR t.name = $1 ORDER BY 1, 2""", team)


@server.tool(description="Budget status per team for the current month: monthly budget vs spend so far.")
async def budgets() -> list[dict]:
    return await q("""SELECT t.name AS team, t.budget_inr, t.rpm,
                             round(coalesce(sum(tr.cost_inr), 0)::numeric, 4) AS spent_this_month_inr
                      FROM teams t LEFT JOIN traces tr ON tr.team_id = t.id AND tr.ts >= date_trunc('month', now())
                      GROUP BY t.id ORDER BY spent_this_month_inr DESC""")


def http_app():
    """Streamable HTTP transport behind a static bearer token (MCP_TOKEN)."""
    from starlette.responses import JSONResponse
    token = os.environ.get("MCP_TOKEN")
    if not token:
        sys.exit("MCP_TOKEN is required for the HTTP transport")
    app = server.streamable_http_app(stateless_http=True, host="0.0.0.0")

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            auth = dict(scope["headers"]).get(b"authorization", b"").decode()
            if auth != f"Bearer {token}":
                return await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
        return await app(scope, receive, send)
    return guarded


if __name__ == "__main__":
    if "--http" in sys.argv:
        import uvicorn
        uvicorn.run(http_app(), host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8003")), log_level="warning")
    else:
        server.run("stdio")
