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

## Environment Variables

Copy `.env.example` to `.env` and configure:

| Variable | Description |
| :--- | :--- |
| `DATABASE_URL` | PostgreSQL DSN (e.g., `postgresql://postgres:admin@localhost:5432/tomato_db`) |
| `REDIS_URL` | Redis DSN (e.g., `redis://localhost:6379`) |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` for eval |
| `ENABLE_EVAL_ENDPOINTS` | `false` by default; set `true` to enable `POST /api/eval/actors` |
| `LLM_API_KEY` | Optional Groq / OpenAI-compatible API key (uses deterministic fallback when empty) |
| `LLM_BASE_URL` | Default `https://api.groq.com/openai/v1/chat/completions` |
| `LLM_MODEL` | Default `llama-3.1-8b-instant` |

## Local Development

```powershell
uv sync
uv run python manage.py migrate
uv run uvicorn config.asgi:application --reload --workers 1
```

Optional standalone dispatcher process (set `DISPATCH_WORKER_AUTOSTART=false` on web process):

```powershell
uv run python manage.py run_dispatcher
```

## SSE Live Tracking Protocol

Endpoint: `GET /api/orders/<order_id>/track`

Header: `Authorization: Bearer <jwt>` (query-string tokens are **not** accepted).

Events emitted (`text/event-stream`):
- `snapshot`: initial order status, assigned rider, location, and ETA
- `order.status`: emitted on status changes and rider assignment
- `rider.location`: emitted on each assigned rider ping
- `eta.updated`: recalculated two-leg ETA on each ping
- `: keepalive` comment every 15 seconds

## Running Tests & Simulator

```powershell
uv run python manage.py test
uv run python manage.py spectacular --validate
uv run python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
```

## Render Deployment

- **Build command:** `./build.sh`
- **Start command:** `uv run uvicorn config.asgi:application --host 0.0.0.0 --port $PORT --workers 1`
- Set `DATABASE_URL` (Neon Free), `REDIS_URL` (Upstash Free), `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`, and `ENABLE_EVAL_ENDPOINTS=true`.
