---
type: Gotcha
title: Orphaned gateway processes served stale code on port 8000
description: Forked embedding-pool children ignored SIGTERM and outlived restarts; uvicorn workers kept the socket.
tags: [dev-env, processes]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T10:30:00Z }
status: stable
---

- Symptom: a fix "didn't work" intermittently (Gemini signature 400s after the fix), and a new gateway never became healthy.
- Cause 1: the ProcessPoolExecutor forked from a uvicorn worker inherits uvicorn's SIGTERM handler (it only sets a flag), so the children never exit. Fix: `mp_context=spawn` plus an initializer that restores `SIG_DFL` (`tomato/embed.py`).
- Cause 2: killing the `uv run` PID does not reliably take down uvicorn's `--workers` children, which keep the listening socket. Fix: `scripts/dev.sh` starts each service with `setsid` and stops it with `kill -- -PGID`.
- Check: `ps -eo args | awk '$1 ~ /acio\/.venv\//' | wc -l` should drop to 0 after `scripts/dev.sh stop`.
- zsh trap again: `kill $pids` with a multi-line variable passes one argument; use `xargs`.
