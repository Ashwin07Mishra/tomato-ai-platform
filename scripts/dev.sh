#!/usr/bin/env bash
# Local stack without Docker for the app services. Postgres+pgvector and Redis run in containers.
#   scripts/dev.sh start   (MOCK=1 adds the mock upstream as providers "mock"/"mockalt";
#                           OFFLINE=1 = mock providers only, real keys ignored: what the test suite expects)
#   scripts/dev.sh stop
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p .run
[ -f .env ] && set -a && . ./.env && set +a
[ "${OFFLINE:-0}" = 1 ] && { unset GROQ_API_KEY GEMINI_API_KEY OPENAI_API_KEY OPENROUTER_API_KEY; MOCK=1; }
export DATABASE_URL=${DATABASE_URL:-postgresql://tomato:tomato@127.0.0.1:5433/tomato}
export REDIS_URL=${REDIS_URL:-redis://127.0.0.1:6380/0}
export GATEWAY_URL=${GATEWAY_URL:-http://127.0.0.1:8000}
export EVAL_HOOKS=${EVAL_HOOKS:-1}
export EMBED_WORKERS=${EMBED_WORKERS:-2}
[ "${MOCK:-0}" = 1 ] && export MOCK_LLM_URL=http://127.0.0.1:9000/v1

# each service runs in its own process group so stop also kills its children (uvicorn workers, embedding pools)
stop() { for f in .run/*.pid; do [ -f "$f" ] || continue; kill -- "-$(cat "$f")" 2>/dev/null || true; done  # || true: stale pid files must not trip set -e
  for f in .run/*.pid; do [ -f "$f" ] || continue  # wait until they are gone, or the next start finds its ports taken
    for _ in $(seq 50); do kill -0 -- "-$(cat "$f")" 2>/dev/null || break; sleep 0.2; done; rm -f "$f"; done; }
run() { name=$1; shift; setsid nohup "$@" > ".run/$name.log" 2>&1 & echo $! > ".run/$name.pid"; }

case "${1:-start}" in
  stop) stop ;;
  start)
    stop
    docker start tomato-pg tomato-redis >/dev/null 2>&1 || {
      docker run -d --name tomato-pg -e POSTGRES_USER=tomato -e POSTGRES_PASSWORD=tomato -e POSTGRES_DB=tomato -p 127.0.0.1:5433:5432 pgvector/pgvector:pg16
      docker run -d --name tomato-redis -p 127.0.0.1:6380:6379 redis:7-alpine; sleep 3; }
    [ "${MOCK:-0}" = 1 ] && run mock uv run uvicorn tomato.mock_llm:app --port 9000 --log-level warning
    run gateway uv run uvicorn tomato.gateway:app --port 8000 --workers ${GATEWAY_WORKERS:-4} --log-level warning
    run control uv run uvicorn tomato.control:app --port 8001 --log-level warning
    run worker  uv run python -m tomato.worker
    for i in $(seq 1 60); do curl -sf localhost:8000/healthz >/dev/null && break; sleep 1; done
    uv run python -m tomato.seed
    run evals   uv run python -m tomato.evals
    run agent   uv run uvicorn agent.app:app --port 8002 --log-level warning
    echo "gateway :8000  control :8001/admin  agent :8002  (logs in .run/)" ;;
esac
