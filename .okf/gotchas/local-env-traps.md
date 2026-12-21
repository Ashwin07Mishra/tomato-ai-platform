---
type: Gotcha
title: Local environment traps (zsh, MCP SDK 2.x, compose plugin, host Postgres)
description: Small things that cost time in this repo's dev environment.
tags: [dev-env]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T09:30:00Z }
status: stable
---

- **zsh does not word-split unquoted variables**: `A="-u admin:admin"; curl $A ...` sends one bogus argument. Write the flags inline.
- **MCP Python SDK is 2.x**: `FastMCP` is now `mcp.server.mcpserver.MCPServer`; HTTP app is `server.streamable_http_app(stateless_http=True, host="0.0.0.0")`.
- **No `docker compose` plugin on this machine**, and the auto-mode classifier blocked installing it. Verify the image with `docker build` / `docker run --network host`; compose itself is unverified locally.
- **The host Postgres 14 on :5432 has no pgvector**. The project uses the `tomato-pg` container on :5433 and Redis on :6380 (host Redis 6 on :6379 belongs to something else).
- The fastembed model downloads from Hugging Face on first use. The Docker image bakes it in (`FASTEMBED_CACHE_PATH=/app/.models`).
