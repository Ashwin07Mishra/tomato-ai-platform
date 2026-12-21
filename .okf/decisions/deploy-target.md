---
type: Decision
title: Deploy target - Oracle Cloud Always Free ARM VM (proposed, awaiting user)
description: Free hosting research (Dec 2026) and why a free VM running docker compose beats free PaaS tiers for this app.
tags: [deploy]
generated: { by: claude-code/claude-opus-5-5, at: 2026-12-21T10:30:00Z }
status: draft
---

Needs: ~6 Python services, Postgres+pgvector, Redis, ~1.5 GB RAM, SSE, always on during grading. Railway's free usage is exhausted (user).

- Hugging Face Spaces: Docker Spaces on free cpu-basic now **require PRO** (HF docs, Dec 2026). Out unless the user has PRO.
- Render, Koyeb: 512 MB RAM, 0.1 CPU, sleep when idle; Render's free Postgres expires after 30 days, and workers are paid. Too small.
- Fly.io, Railway: small monthly credit only. Northflank Sandbox: ~$20/month of resources, 2 services + 1 DB, card required. Would need heavy repacking.
- **Oracle Cloud Always Free**: ARM A1 VM with 2 OCPU / 12 GB (halved from 4/24 in June 2026), always on, card for identity verification. Runs `docker compose up` unchanged (all deps have aarch64 wheels). **Recommended.**
- Fallbacks: a Cloudflare quick tunnel from the dev laptop (instant, but only live while the laptop is on), or cloud trial credits (GCP $300 / 90 days) on a small VM.
- TLS without a domain: Caddy with `<ip>.sslip.io` as DOMAIN.
