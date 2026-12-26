# Tomato Live — Order Dispatch & Live Tracking Backend

Modular Django 6.1 + DRF + PostgreSQL + Redis GEO + Uvicorn ASGI backend implementing concurrent-safe dispatch, 5s rider location tracking, SSE live ETAs, HMAC-verified idempotent payment webhooks, and tool-grounded AI support.

## Stack

- **API:** Django 6.1 + Django REST Framework + SimpleJWT + `drf-spectacular` (`GET /docs`)
- **ASGI:** Uvicorn (`--workers 1` on Render Free)
- **Database:** PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`, partial unique constraints, `CHECK` constraints)
- **Locations:** Redis GEO (`riders:geo`) + 60s heartbeat keys (`rider:hb:<id>`)
- **Background Queue:** PostgreSQL-backed `DispatchJob` transactional outbox + supervised worker thread
- **Realtime Tracking:** Async SSE (`GET /api/orders/:id/track`) with `Authorization: Bearer <token>`
- **AI Support:** OpenAI-compatible tool-calling via `httpx` (Groq default) + deterministic tool-backed fallback

## Core Endpoints

- `GET /health` — PostgreSQL and Redis health probe
- `GET /docs` / `GET /api/schema` — Swagger UI and OpenAPI 3 schema *(SSE route documented below)*
- `POST /api/auth/token`, `POST /api/auth/token/refresh` — JWT token issuance/refresh
- `POST /api/eval/actors` — Seed test actors (requires `ENABLE_EVAL_ENDPOINTS=true`)
- `POST /api/orders` *(header: `Idempotency-Key`)*, `GET /api/orders/:id`, `POST /api/orders/:id/status`
- `POST /api/riders/:id/location`, `GET /api/riders/:id/offers`, `POST /api/riders/:id/offers/:offerId/accept`
- `GET /api/orders/:id/track` — Async SSE live tracking
- `POST /api/payments/webhook` *(header: `X-Signature: t=...,v1=...`)*
- `POST /api/support/ask` — Tool-grounded order support and delay classification

## Environment Variables

Copy `.env.example` to `.env` and configure:

| Variable | Description |
| :--- | :--- |
| `DEBUG` | `true` locally; set `false` on deployment |
| `SECRET_KEY` | Strong random signing secret in deployment |
| `DATABASE_URL` | PostgreSQL DSN (e.g., `postgresql://postgres:admin@localhost:5432/tomato_db`) |
| `MIGRATION_DATABASE_URL` | Optional direct (non-pooler) Neon URL used only during `build.sh` migrations |
| `REDIS_URL` | Redis DSN (e.g., `redis://localhost:6379`) |
| `ASGI_SYNC_EXECUTOR_WORKERS` | Sync DRF threadpool size (default `4`) |
| `DB_CONN_MAX_AGE` | Persistent DB connection max age in seconds (default `60`) |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` for eval |
| `ENABLE_EVAL_ENDPOINTS` | `false` by default; set `true` to enable `POST /api/eval/actors` |
| `DISPATCH_JOB_LEASE_SECONDS` | Lease timeout before reclaiming stale `RUNNING` jobs (default `60`) |
| `DISPATCH_JOB_REAPER_INTERVAL_SECONDS` | Periodic stale-job sweep interval (default `15`) |
| `RIDER_HEARTBEAT_TTL_SECONDS` | Rider offline detection TTL (default `60`) |
| `SSE_KEEPALIVE_SECONDS` | SSE `: keepalive` comment interval (default `15`) |
| `LLM_API_KEY` | Optional Groq / OpenAI-compatible API key (uses deterministic fallback when empty) |
| `LLM_BASE_URL` | Default `https://api.groq.com/openai/v1/chat/completions` |
| `LLM_MODEL` | Default `llama-3.1-8b-instant` |
| `LLM_TIMEOUT_SECONDS` | HTTP timeout for LLM calls (default `15`) |

## Local Development

```powershell
uv sync
uv run python manage.py migrate
uv run uvicorn config.asgi:application --reload --workers 1