---
okf_version: "0.2"
---

* [Project overview](project.md) - Tomato AI Platform: goal, stack, how to run/test, current state, next steps
* [Problem statement](../problem-statement.md) - Full original brief (requirements M1-M8, G1-G3, bonus, eval checklist)
* [Submission checklist](../submission-checklist.md) - Deliverable requirements: public repo, no secrets, live link, README and ARCHITECTURE.md contents
* [Stack decision](decisions/stack.md) - Why Python/FastAPI + Postgres/pgvector + Redis + local ONNX embeddings, and what was rejected
* [Semantic cache design](decisions/semantic-cache.md) - Scope hash, exact guard, two tiers, 20 ms budget, async indexing
* [Embedding hot-path performance](gotchas/embedding-hot-path.md) - How p95 overhead went from 252 ms to 47 ms, and the timeout caveat
* [Local environment traps](gotchas/local-env-traps.md) - zsh word splitting, MCP SDK 2.x, missing compose plugin, ports
* [Deploy target](decisions/deploy-target.md) - Live on Vercel + Neon + Upstash free plans; what was rejected and why
* [Serverless instance traps](gotchas/serverless-instances.md) - What broke on parallel short-lived instances; Neon URL, DNS and Gemini quirks
* [Process orphans](gotchas/process-orphans.md) - Forked embedding pools and uvicorn workers outliving restarts and serving stale code
* [Provider quirks](gotchas/provider-quirks.md) - Groq/Gemini model drift, thought_signature, reasoning max_tokens, free-tier rate limits
