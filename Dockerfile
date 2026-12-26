FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH=/app/.venv/bin:$PATH FASTEMBED_CACHE_PATH=/app/.models PYTHONUNBUFFERED=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# bake the embedding model into the image: no download at start-up, no Hugging Face dependency in production
RUN python -c "from fastembed import TextEmbedding; TextEmbedding('sentence-transformers/all-MiniLM-L6-v2')"
COPY tomato ./tomato
COPY agent ./agent
COPY loadtest ./loadtest
# default: every service in one process (tomato/serve.py), for one-container hosts such as Vercel; compose overrides it per service
ENV PORT=80
EXPOSE 80 8000 8001 8002 8003
CMD ["python", "-m", "tomato.serve"]
