"""Tomato refund-resolution agent. It talks to LLMs only through the Tomato gateway (OpenAI SDK, base_url = gateway).
Its system prompt comes from the prompt registry (refund-agent-system @ production); every LLM call carries
X-Tomato-Session so the whole conversation is one filterable group of traces."""
import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from openai import APIStatusError, AsyncOpenAI

from . import orders

GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8000")
MODEL = os.environ.get("AGENT_MODEL", "auto")
MAX_STEPS = 8
SESSIONS: dict[str, list] = {}  # ponytail: in-memory history, lost on restart; move to Redis if the agent scales out
client: AsyncOpenAI | None = None


@asynccontextmanager
async def lifespan(app):
    global client
    orders.init()
    key = os.environ.get("AGENT_API_KEY")
    if not key:  # bootstrap a key for the refund-agent team (the only platform access the agent has besides the gateway)
        from tomato import auth, db
        await db.connect(min_size=1, max_size=2)
        key = await auth.service_key("refund-agent")
        await db.close()
    client = AsyncOpenAI(base_url=f"{GATEWAY}/v1", api_key=key, max_retries=0, timeout=90)
    yield


app = FastAPI(title="Tomato refund agent", lifespan=lifespan)


async def run_turn(session: str, text: str) -> dict:
    history = SESSIONS.setdefault(session, [])
    history.append({"role": "user", "content": text})
    steps = []
    for _ in range(MAX_STEPS):
        resp = await client.chat.completions.with_raw_response.create(
            model=MODEL, messages=history, tools=orders.TOOLS,
            extra_body={"prompt": {"name": "refund-agent-system", "label": "production", "variables": {"today": date.today().isoformat()}}},
            extra_headers={"X-Tomato-Session": session})
        trace_id, served_by = resp.headers.get("x-tomato-trace-id"), resp.headers.get("x-tomato-model")
        msg = resp.parse().choices[0].message
        entry = {"role": "assistant", "content": msg.content}
        if msg.tool_calls:
            entry["tool_calls"] = [{"id": tc.id, "type": "function", "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                                   for tc in msg.tool_calls]
        history.append(entry)
        if not msg.tool_calls:
            return {"reply": msg.content, "steps": steps, "model": served_by, "trace_id": trace_id}
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            result = orders.call(tc.function.name, args)
            steps.append({"tool": tc.function.name, "args": args, "result": result, "model": served_by, "trace_id": trace_id})
            history.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, ensure_ascii=False)})
    return {"reply": "Sorry, I couldn't finish that. A human agent will follow up.", "steps": steps}


@app.post("/chat")
async def chat(request: Request):
    b = await request.json()
    session = b.get("session") or "agent-" + uuid.uuid4().hex[:12]
    try:
        out = await run_turn(session, b["message"])
    except APIStatusError as e:  # gateway said no (budget, rate limit, blocked topic, outage): show it, keep history sane
        SESSIONS.get(session, [None]).pop()
        try:
            err = e.response.json()["error"]
        except Exception:
            err = {"message": str(e)}
        return JSONResponse({"session": session, "error": err, "status": e.status_code}, status_code=200)
    return {"session": session, **out}


@app.post("/reset")
async def reset(request: Request):
    SESSIONS.pop((await request.json()).get("session"), None)
    return {"ok": True}


@app.get("/orders")
async def list_all():
    with orders.conn() as c:
        rows = c.execute("""SELECT o.id, cu.name, cu.email, cu.phone, o.restaurant, o.total, o.delivered_at,
                                   max(0, o.actual_min - o.promised_min) AS minutes_late FROM orders o JOIN customers cu ON cu.id=o.customer_id ORDER BY o.id""").fetchall()
        return [dict(r) for r in rows]


@app.get("/")
async def index():
    return FileResponse(Path(__file__).parent / "index.html")


@app.get("/healthz")
async def healthz():
    return {"ok": True}
