---
type: Gotcha
title: Real provider quirks (Groq, Gemini free tiers)
description: Model availability, Gemini thought_signature, reasoning-token budgets and free-tier rate limits.
tags: [providers, groq, gemini]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T10:30:00Z }
status: stable
---

- **Model ids drift**: as of 2026-12-21 Groq serves `openai/gpt-oss-20b`, `openai/gpt-oss-120b`, `qwen/qwen3.8-27b` (no Llama). Gemini 2.5 returns 404 "no longer available to new users"; use `gemini-3.5-flash-lite` / `gemini-3.5-flash`. Probe with `/models` plus a tool-call and streamed-usage request before adding a model to `tomato/catalog.py`.
- **Gemini 3 `thought_signature`**: tool calls come back with `extra_content.google.thought_signature`, and the next turn is rejected (400) without it. Clients must echo the full tool_call (the agent uses `tc.model_dump()`). The gateway adds the placeholder `skip_thought_signature_validator` to unsigned calls and strips `extra_content` for other providers (`providers._portable_tool_calls`).
- **Reasoning models eat `max_tokens`**: gpt-oss counts thinking against max_tokens, so tiny limits (3–5) return empty answers. Judges and classifiers use 300–400.
- **`gemini-3.5-flash` is often 503 "high demand"**. 503 now falls back immediately (no same-provider retry).
- **Free-tier RPM limits** (roughly 15–30/min per model): concurrent evals got 429s, which opened breakers. The eval runner uses concurrency 2 and backoff with retries.
