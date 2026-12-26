"""Every service in one process behind one port, for hosts that give you a single container (Vercel, Render, ...).
Same routing as the Caddyfile. docker compose runs the services separately instead. Run: python -m tomato.serve"""
import asyncio
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager

PORT = int(os.environ.get("PORT", "80"))
os.environ["GATEWAY_URL"] = f"http://127.0.0.1:{PORT}"  # the agent and evals call the gateway like any client; set before imports

from starlette.applications import Starlette
from starlette.responses import RedirectResponse

from agent.app import app as agent
from . import control, db, evals, gateway, mcp_server, traces, worker

log = logging.getLogger("tomato.serve")
mcp = mcp_server.http_app() if os.environ.get("MCP_TOKEN") else None


async def forever(job):
    while True:
        try:
            await job()
        except Exception:
            log.exception("%s crashed, restarting", job.__module__)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(_):
    await db.connect(max_size=15)  # first caller wins: the services below share this pool
    async with AsyncExitStack() as stack:
        for sub in filter(None, (gateway.app, control.app, agent, mcp)):
            await stack.enter_async_context(sub.router.lifespan_context(sub))
        jobs = [asyncio.create_task(forever(j)) for j in (worker.main, evals.main)]
        yield
        for j in jobs:
            j.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)


root = Starlette(lifespan=lifespan)


async def serve_gateway(scope, receive, send):
    """Serverless hosts may freeze the process once a response ends, so keep it open (body already delivered) until
    the charge, trace and cache writes are in Redis."""
    held = False

    async def hold(msg):
        nonlocal held
        if msg["type"] == "http.response.body" and not msg.get("more_body"):
            held, msg = True, {**msg, "more_body": True}
        await send(msg)

    await gateway.app(scope, receive, hold)
    if traces._tasks:
        await asyncio.wait(set(traces._tasks), timeout=20)
    if held:
        await send({"type": "http.response.body", "body": b""})


SECURITY = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"strict-origin-when-cross-origin"), (b"permissions-policy", b"camera=(), microphone=(), geolocation=()")]


async def app(scope, receive, send):
    path = scope.get("path", "")
    if scope["type"] == "http":
        raw_send = send

        async def send(msg):
            if msg["type"] == "http.response.start":
                have = {k.lower() for k, _ in msg.get("headers", [])}
                extra = SECURITY + ([(b"cache-control", b"private, no-store")] if not path.startswith("/agent") else [])
                msg = {**msg, "headers": [*msg.get("headers", []), *((k, v) for k, v in extra if k not in have)]}
            await raw_send(msg)
    if scope["type"] != "http":
        target = root
    elif path.startswith(("/v1/", "/api/eval/", "/api/gateway/")) or path == "/healthz":
        target = serve_gateway
    elif path == "/agent":
        target = RedirectResponse("/agent/")
    elif path.startswith("/agent/"):
        target, scope = agent, {**scope, "root_path": "/agent"}
    elif path.startswith("/mcp") and mcp:
        target = mcp
    else:
        target = control.app
    await target(scope, receive, send)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning", proxy_headers=True, forwarded_allow_ips="*")
