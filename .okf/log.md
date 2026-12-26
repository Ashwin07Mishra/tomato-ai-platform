## 2026-12-27

* **Update**: Full audit of the live site. Fixed: blocking self-call that froze the site ([gotcha](/gotchas/serverless-instances.md)), Jinja `row.items`/`row.keys` resolving to dict methods (use `row['items']`), `p` shadowed in base.html, 500s on unknown ids and bad input, "All teams" filter 422, mobile layout, security headers.
* **Update**: Session 3. Deployed to https://tomato-ai-platform-lake.vercel.app; fixed multi-instance bugs, dev.sh restart races and the 429/503 mix-up; agent prompt v3; removed purple and gradients from the UI. Project submitted on AccioJob.

## 2026-12-21

* **Update**: Session 2. Real Groq + Gemini keys in `.env`; catalog updated to the currently served models; fixed Gemini thought_signature portability, eval pacing, orphaned processes; agent prompt v2 promoted via the API; real eval run (v2 100% vs v1 85/65%). UI redesigned. Created the public GitHub repo and pushed. Free-hosting research done; deploy is waiting on the user's choice of host.

* **Update**: Wrote PLAN.md and built the whole platform locally: gateway (streaming, tools, policies, fallback, breaker, chaos), budgets/RPM, PII/topics/schema guardrails, two-tier semantic cache, async trace pipeline, control plane + dashboard, prompt registry + eval runner, refund agent, MCP server, Docker/compose/Caddy, README and ARCHITECTURE. 24 tests pass on the mock upstream.
* **Update**: Load test p95 gateway overhead 47 ms (cache on) / 10 ms (cache off) after fixing embedding hot-path contention; see [gotcha](/gotchas/embedding-hot-path.md).
* **Update**: Blocked on the user for: real provider keys, deploy target, approval to create the public GitHub repo. The Anthropic adapter was dropped for now.
* **Update**: Saved the submission checklist to `submission-checklist.md` (public repo, 5-day commit history, no secrets, live link, README and ARCHITECTURE.md contents, exact endpoint names) and linked it from the project note.
* **Update**: Saved the Tomato AI Platform problem statement to `problem-statement.md` and created the initial `.okf/` bundle (`index.md`, `project.md`, this log). No code yet.
