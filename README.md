# Tomato Live — Order Dispatch & Live Tracking Backend

Modular Django 6.1 + DRF + PostgreSQL + Redis GEO + Uvicorn ASGI backend implementing concurrent-safe dispatch, 5s rider location tracking, SSE live ETAs, HMAC-verified idempotent payment webhooks, and tool-grounded AI support.

## Stack

- **API:** Django 6.1 + Django REST Framework + SimpleJWT + `drf-spectacular` (`GET /docs`)
- **ASGI:** Uvicorn (`--workers 1` with `ThreadedASGIHandler` in `config/asgi.py`)
- **Database:** PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`, partial unique constraints, `CHECK` constraints)
- **Locations:** Redis GEO (`riders:geo`) + 60s heartbeat keys (`rider:hb:<id>`)
- **Background Queue:** PostgreSQL-backed `DispatchJob` transactional outbox + supervised worker thread (`MAX_DISPATCH_ATTEMPTS = 10` with exponential backoff up to `60s`, `MAX_DISPATCH_AGE_SECONDS = 600`)
- **Realtime Tracking:** Async SSE (`GET /api/orders/:id/track`) with `Authorization: Bearer <token>`
- **AI Support:** OpenAI-compatible tool-calling via `httpx` (Groq default) + deterministic tool-backed fallback

## Core Endpoints

- `GET /health` — PostgreSQL and Redis health probe
- `GET /docs` / `GET /api/schema` — Swagger UI and OpenAPI 3 schema *(SSE route documented below)*
- `POST /api/auth/token`, `POST /api/auth/token/refresh` — JWT token issuance/refresh
- `POST /api/eval/actors` — Seed test actors (requires `ENABLE_EVAL_ENDPOINTS=true`; uses batched Redis pipeline)
- `POST /api/orders` *(header: `Idempotency-Key`)*, `GET /api/orders/:id`, `POST /api/orders/:id/status`
- `POST /api/riders/:id/location`, `GET /api/riders/:id/offers`, `POST /api/riders/:id/offers/:offerId/accept`
- `GET /api/orders/:id/track` — Async SSE live tracking
- `POST /api/payments/webhook` *(header: `X-Signature: t=...,v1=...`)*
- `POST /api/support/ask` — Tool-grounded order support and delay classification

All `/api/*` errors (including unknown routes and non-UUID paths when `DEBUG=false`) return:

```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "Human-readable message.",
    "details": {}
  }
}
```

## Live Tracking SSE (`GET /api/orders/:id/track`)

Because `order_track_sse_view` is a plain async Django view (not a DRF `APIView`), it is documented here rather than in `/api/schema`.

- **Auth:** Strictly `Authorization: Bearer <token>` header. Query-string tokens (`?token=...`) are rejected with `401 UNAUTHORIZED`.
- **Authorized roles:** Owning `CUSTOMER`, owning `RESTAURANT`, assigned `RIDER`, or `ADMIN` (`403 FORBIDDEN` otherwise).
- **Headers:** `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`.
- **Events emitted:**
  - `event: snapshot` — sent immediately on connect (and reconnect) with current order `status`, `payment_status`, `assigned_rider_id`, `rider_location`, `eta`, `restaurant`, and `destination`. Subscribes to the in-memory `OrderEventHub` *before* loading the DB snapshot so no update is missed in between.
  - `event: order.status` — emitted on status changes and rider assignment.
  - `event: rider.location` — emitted on assigned rider location pings while status is `ACCEPTED`, `READY`, or `PICKED_UP`.
  - `event: eta.updated` — emitted alongside `rider.location` with updated two-leg Haversine ETA (`eta_minutes`, `eta_seconds`, `distance_km`, `basis`).
  - `: keepalive` — SSE comment sent every `SSE_KEEPALIVE_SECONDS` (default `15s`) while idle.
- **Termination:** Stream closes automatically after emitting a `snapshot` or `order.status` event with status `DELIVERED` or `CANCELLED`.
- **Reconnect:** Clients simply reopen the GET stream and receive a fresh `snapshot` from PostgreSQL/Redis (no historical event replay).

## Environment Variables

Copy `.env.example` to `.env` and configure:

| Variable | Description |
| :--- | :--- |
| `DEBUG` | `true` locally; set `false` on deployment |
| `SECRET_KEY` | Strong random signing secret in deployment |
| `ALLOWED_HOSTS` | Comma-separated allowed hostnames |
| `DATABASE_URL` | PostgreSQL DSN (e.g., `postgresql://postgres:admin@localhost:5432/tomato_db`) |
| `MIGRATION_DATABASE_URL` | Optional direct (non-pooler) PostgreSQL URL used only during `build.sh` migrations |
| `REDIS_URL` | Redis DSN (e.g., `redis://localhost:6379`) |
| `ASGI_SYNC_EXECUTOR_WORKERS` | Bounded sync DRF threadpool size (`.env.example`: `12`; code default: `4`) |
| `DB_CONN_MAX_AGE` | Persistent DB connection max age in seconds (default `60`) |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` for eval |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | Replay window in seconds (default `300`) |
| `ENABLE_EVAL_ENDPOINTS` | `false` by default; set `true` to enable `POST /api/eval/actors` |
| `DISPATCH_RADIUS_STEPS_KM` | Expanding Redis GEO search radii (default `3.0,6.0,12.0,25.0`) |
| `DISPATCH_OFFER_TTL_SECONDS` | Offer acceptance timeout (default `30`) |
| `DISPATCH_RETRY_BACKOFF_SECONDS` | Base backoff delay when no rider is free (default `5`; capped at `60s`, max `10` attempts / `600s` age) |
| `DISPATCH_POLL_INTERVAL_SECONDS` | Idle worker poll interval (default `0.5`) |
| `DISPATCH_JOB_LEASE_SECONDS` | Lease timeout before reclaiming stale `RUNNING` jobs (default `60`) |
| `DISPATCH_JOB_REAPER_INTERVAL_SECONDS` | Periodic stale-job sweep interval (default `15`) |
| `DISPATCH_WORKER_AUTOSTART` | Start dispatch worker inside ASGI lifespan (default `true`) |
| `RIDER_HEARTBEAT_TTL_SECONDS` | Rider offline detection TTL (default `60`) |
| `SSE_KEEPALIVE_SECONDS` | SSE `: keepalive` comment interval (default `15`) |
| `ETA_ROAD_FACTOR` / `ETA_AVG_SPEED_KMH` | ETA model constants (default `1.3` / `25.0`) |
| `LLM_API_KEY` | Optional Groq / OpenAI-compatible API key (uses deterministic fallback when empty) |
| `LLM_BASE_URL` | Default `https://api.groq.com/openai/v1/chat/completions` |
| `LLM_MODEL` | Default `llama-3.1-8b-instant` |
| `LLM_TIMEOUT_SECONDS` | HTTP timeout for LLM calls (default `15`) |

## Local Development

```powershell
uv sync
uv run python manage.py migrate
uv run uvicorn config.asgi:application --reload --workers 1
```

Run the standalone dispatcher separately (optional; set `DISPATCH_WORKER_AUTOSTART=false` on the web process):

```powershell
uv run python manage.py run_dispatcher
```

## Testing & Verification

Run Django unit/concurrency tests and OpenAPI validation against local PostgreSQL and Redis:

```powershell
$env:DATABASE_URL="postgresql://postgres:admin@localhost:5432/tomato_db"
$env:REDIS_URL="redis://localhost:6379"
uv run python manage.py test -v 2
uv run python manage.py spectacular --validate --file NUL
```

Run the simulator (`scripts/simulate.py`) or full end-to-end suite (`scripts/test_suite.py`):

```powershell
uv run python scripts/simulate.py --url http://127.0.0.1:8000 --riders 100 --orders 200
uv run python scripts/test_suite.py --mode local-example --level moderate --start-server --check-db
```

*(When repeating local load benchmarks, truncate DB tables and run `FLUSHDB` on Redis between runs so leftover `READY` orders or `riders:geo` members don't contaminate the next run.)*
