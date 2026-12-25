# Tomato Live — Deployment and Configuration

Reflects the actual Render Free + Neon Free + Upstash Free deployment at `https://tomato-hb7f.onrender.com/`. No secrets or credentials are included.

---

## 1. Hosting & External Services

| Service | Role | Key Constraint |
| :--- | :--- | :--- |
| **Render Free Web Service** | Hosts single Uvicorn ASGI container (`--workers 1`) | Spins down when idle (cold start); constrained RAM/CPU; only uploads project directory (`$PWD`) to runtime container |
| **Neon Free PostgreSQL** | Primary ACID database (`DATABASE_URL`) | Autosuspends when idle; pooled `-pooler.` endpoint uses PgBouncer transaction pooling |
| **Upstash Free Redis** | Rider GEO index + 60s heartbeats (`REDIS_URL`) | TLS (`rediss://`); monthly free-tier command quota |
| **Groq (or OpenAI-compatible)** | Optional LLM tool-calling for `POST /api/support/ask` | Falls back deterministically if `LLM_API_KEY` is empty |

---

## 2. Python & Dependency Management (`uv`)

- Declared in [pyproject.toml](../pyproject.toml): `requires-python = ">=3.15"`.
- Locked in [uv.lock](../uv.lock).
- Local development uses `uv` with Python `3.15.2` (no `.python-version` file is present).

### Render Build Quirks Solved in [build.sh](../build.sh)
During deployment, Render's build image hit three `uv` / Python 3.15 issues that [build.sh](../build.sh) explicitly handles:
1. Render sets `UV_PYTHON_DOWNLOADS=never` and `UV_NO_MANAGED_PYTHON` / `UV_PYTHON_PREFERENCE=only-system`. `build.sh` runs `unset UV_NO_MANAGED_PYTHON`, sets `UV_PYTHON_DOWNLOADS=automatic` and `UV_PYTHON_PREFERENCE=only-managed`.
2. Render only copies the project directory (not `/opt/render/.local/share/uv/python/`) into the runtime container. `build.sh` sets `UV_PYTHON_INSTALL_DIR="$PWD/.uv-python"` and runs `uv sync --frozen --link-mode=copy` so the Python 3.15 interpreter travels inside the uploaded build artifact.
3. Because Render's runtime environment also sets `UV_PYTHON_PREFERENCE=only-system`, the **Start Command invokes `.venv/bin/uvicorn` directly** instead of `uv run uvicorn`.

---

## 3. Build and Start Commands

- **Render Build Command:** `./build.sh` (or `bash build.sh` if execute bit is not preserved)
  1. Installs `uv` if absent and prepends `$HOME/.local/bin` to `PATH`.
  2. Installs managed Python 3.15 into `$PWD/.uv-python`.
  3. Runs `uv sync --frozen --link-mode=copy`.
  4. Runs `manage.py migrate --noinput` using `MIGRATION_DATABASE_URL` when set, otherwise `DATABASE_URL`.
- **Render Start Command:**
  ```bash
  .venv/bin/uvicorn config.asgi:application --host 0.0.0.0 --port $PORT --workers 1
  ```
- **Optional Standalone Dispatcher:**
  ```bash
  uv run python manage.py run_dispatcher
  ```
  (Set `DISPATCH_WORKER_AUTOSTART=false` on the web service if running separately.)

---

## 4. Environment Variables

Referenced in [config/settings.py](../config/settings.py) and [.env.example](../.env.example):

### Required on Render
| Variable | Purpose |
| :--- | :--- |
| `SECRET_KEY` | Django signing secret (set to strong random value) |
| `DEBUG` | Set `false` in deployment (code default `True`) |
| `DATABASE_URL` | Neon PostgreSQL DSN (`postgresql://...`; pooled `-pooler.` supported) |
| `REDIS_URL` | Upstash Redis DSN (`rediss://...`) |
| `PAYMENT_WEBHOOK_SECRET` | HMAC-SHA256 signing secret (`whsec_aiopen_r2_test` for eval) |
| `ENABLE_EVAL_ENDPOINTS` | Default `false` in code; set `true` to enable `POST /api/eval/actors` |

### Optional / Tuning
| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `MIGRATION_DATABASE_URL` | `""` | Direct (non-pooler) Neon URL used only by `build.sh` migrations |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1,testserver` | Extra allowed hosts; `RENDER_EXTERNAL_HOSTNAME` is auto-appended |
| `DB_CONN_MAX_AGE` | `60` | Persistent connection max age in seconds (`CONN_HEALTH_CHECKS=True`) |
| `ASGI_SYNC_EXECUTOR_WORKERS` | `4` | Max threads in `ThreadedASGIHandler` sync executor |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | `300` | Replay window for `X-Signature` timestamp |
| `DISPATCH_RADIUS_STEPS_KM` | `3.0,6.0,12.0,25.0` | Expanding Redis GEO search radii |
| `DISPATCH_OFFER_TTL_SECONDS` | `30` | Offer acceptance timeout before expiry/reassignment |
| `DISPATCH_RETRY_BACKOFF_SECONDS` | `5` | Retry delay when no rider is available |
| `DISPATCH_POLL_INTERVAL_SECONDS` | `0.5` | Idle worker poll interval |
| `DISPATCH_JOB_LEASE_SECONDS` | `60` | Lease duration before a `RUNNING` job becomes reclaimable |
| `DISPATCH_JOB_REAPER_INTERVAL_SECONDS` | `15` | Periodic stale-job sweep interval |
| `DISPATCH_WORKER_AUTOSTART` | `true` | Auto-start dispatch worker thread inside ASGI lifespan |
| `RIDER_HEARTBEAT_TTL_SECONDS` | `60` | Redis heartbeat key TTL before rider is treated as offline |
| `SSE_KEEPALIVE_SECONDS` | `15` | SSE `: keepalive` comment interval |
| `ETA_ROAD_FACTOR` | `1.3` | Haversine distance multiplier |
| `ETA_AVG_SPEED_KMH` | `25.0` | Assumed average delivery speed |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1/chat/completions` | OpenAI-compatible Chat Completions URL |
| `LLM_API_KEY` | `""` | Optional LLM API key; deterministic fallback when empty |
| `LLM_MODEL` | `llama-3.1-8b-instant` | Model identifier |
| `LLM_TIMEOUT_SECONDS` | `15` | HTTP timeout for LLM calls |

---

## 5. Database Connection & Static Files Notes

- `_parse_database_url` ([config/settings.py](../config/settings.py)) requires scheme `postgres` or `postgresql` (SQLite is intentionally rejected) and forwards `sslmode` and `channel_binding` query params to `psycopg`.
- `CONN_HEALTH_CHECKS=True` checks persistent sockets before reuse, preventing errors after Neon autosuspend/resume.
- `SELECT ... FOR UPDATE` locks are transaction-scoped and work correctly with Neon's PgBouncer transaction pooler.
- `collectstatic` is **not run** because `STATIC_ROOT` is unset and `drf-spectacular` serves Swagger UI assets from CDN.

---

## 6. Health Checks & Lifecycle

- Configure Render health check path to **`/health`**.
- On startup, Uvicorn triggers `lifespan.startup` → initializes the bounded sync `ThreadPoolExecutor` and starts **one** `tomato-dispatch-worker` daemon thread (guarded by `_worker_lock`).
- On shutdown, `lifespan.shutdown` stops the dispatch worker (`timeout=5.0`) and shuts down the sync executor (`wait=True`).
- On cold start, first request incurs Render spin-up + Neon wake-up latency (observed `3208ms` on initial `/health` probe).
