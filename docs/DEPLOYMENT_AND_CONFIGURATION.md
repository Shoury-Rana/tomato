# Tomato Live — Deployment and Configuration

Reflects the live **Azure for Students VM + Docker Compose + Caddy TLS** deployment at `https://tomato.shouryrana.com`. No secrets, private keys, or raw VM IP addresses are committed here.

---

## 1. Hosting & Infrastructure

| Component | Configuration | Notes |
| :--- | :--- | :--- |
| **Azure VM (`vps-1`)** | `Standard_B2ats_v2` (2 vCPU AMD, 1 GiB RAM, x64), `Ubuntu Server 24.04 LTS`, `Malaysia West` | Eligible for 750 hrs/mo Azure for Students 12-month free quota; `Auto-shutdown: Off`, `Backup: Off` |
| **Swapfile** | `2 GiB` `/swapfile`, `vm.swappiness=20` (persisted in `/etc/fstab` & `/etc/sysctl.d/99-swap.conf`) | Protects Docker builds and `100r/300o` traffic bursts against OOM |
| **OS Disk** | `64 GiB (P6)` Premium SSD LRS (`Delete OS disk with VM: Yes`) | Covered by Azure for Students 12-month free allowance (2× P6) |
| **Public IP** | Standard SKU, Static IPv4 (`Delete public IP and NIC: Enabled`) | `~$3.65/mo` against `$100` student credit |
| **Azure NSG (`vps-1-nsg`)** | Inbound TCP `22` (SSH), `80` (HTTP), `443` (HTTPS) only | `5432`, `6379`, and `8000` are **never** exposed externally |
| **DNS** | Cloudflare Registrar: `A` record `tomato` → `<VM_STATIC_IP>`, **DNS only (grey cloud)** | Avoids Cloudflare Free Bot Fight Mode breaking API evaluators and proxy timeouts/buffering on SSE |
| **LLM Provider** | Groq OpenAI-compatible Chat Completions API (outbound HTTPS) | Falls back deterministically if `LLM_API_KEY` is blank or upstream fails |

---

## 2. Container Stack (`docker-compose.yml`)

All 4 services use `restart: unless-stopped` and JSON log rotation (`max-size: "10m"`, `max-file: "3"`).

| Service | Image / Build | Ports Published | Volumes | Least-Privilege Env |
| :--- | :--- | :--- | :--- | :--- |
| `postgres` | `postgres:17-alpine` | None (internal only) | `pgdata:/var/lib/postgresql/data` | `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` only |
| `redis` | `redis:8-alpine` | None (internal only) | `redis_data:/data` | None |
| `web` | Built from [Dockerfile](../Dockerfile) | None (`expose: 8000`) | None (stateless) | `.env` + Compose-computed `DATABASE_URL` |
| `caddy` | `caddy:2-alpine` | `80:80`, `443:443` | `./caddy:/etc/caddy:ro`, `caddy_data:/data`, `caddy_config:/config` | `APP_DOMAIN` only |

### Key Implementation Details
- **`Dockerfile`:** Multi-arch `python:3.15-slim` (standard CPython, **not** free-threaded `3.15t`) + `libpq5` (required at runtime by pure-Python `psycopg>=3.3.11`) + `ca-certificates` (outbound HTTPS to Groq) + `ghcr.io/astral-sh/uv:0.14`. Runs `uv sync --locked --no-dev --no-install-project` and drops privileges to non-root `appuser`.
- **`docker/entrypoint.sh`:** Runs `manage.py migrate --noinput` (up to 5 retries with 3s sleep), then `exec "$@"` so Uvicorn becomes PID 1 and handles `SIGTERM` cleanly (`stop_grace_period: 15s` lets `config/asgi.py` drain the dispatch worker and executor).
- **Uvicorn command:** `--workers 1 --timeout-keep-alive 30 --proxy-headers --forwarded-allow-ips '*'`. Never increase `--workers` above `1` (in-memory `OrderEventHub` + lifespan worker thread).
- **`caddy/Caddyfile`:** Mounted as a **directory** (`./caddy:/etc/caddy:ro`) to avoid single-file bind-mount inode reload bugs. Uses `flush_interval -1` and omits `encode gzip` so SSE frames stream immediately.
- **Line endings:** `.gitattributes` enforces LF on `*.sh`, `Dockerfile`, `Caddyfile`, `docker-compose.yml`, and `.env.azure.example` so Windows commits run cleanly on Ubuntu.
- **PostgreSQL pinning:** Pinned to `postgres:17-alpine` because PostgreSQL 18+ changed the default `PGDATA` layout.

### 1 GiB RAM Tuning (`Standard_B2ats_v2`)
- `postgres` `command`: `shared_buffers=64MB`, `work_mem=2MB`, `maintenance_work_mem=32MB`, `effective_cache_size=128MB`, `max_connections=40` (`shm_size: 128mb`).
- `redis` `command`: `--save 60 1 --loglevel warning --maxmemory 96mb --maxmemory-policy noeviction`.
- `.env`: `ASGI_SYNC_EXECUTOR_WORKERS=8` (lighter RAM footprint than `12` while maintaining concurrent DRF handling).

---

## 3. Environment Variables

Defined in [config/settings.py](../config/settings.py) and templated in [.env.azure.example](../.env.azure.example):

### Required in Production (`.env` on VM — never commit)
| Variable | Value / Format | Purpose |
| :--- | :--- | :--- |
| `APP_DOMAIN` | `tomato.shouryrana.com` | Caddy TLS site address |
| `DEBUG` | `false` *(code default `True`)* | Disables debug tracebacks; enables JSON `404`/`500` handlers on `/api/*` |
| `SECRET_KEY` | `openssl rand -hex 32` | Django/JWT signing secret (do not rotate while tokens are live) |
| `ALLOWED_HOSTS` | `tomato.shouryrana.com,localhost,127.0.0.1` | Keep `localhost,127.0.0.1` for container `/health` probes |
| `CSRF_TRUSTED_ORIGINS` | `https://tomato.shouryrana.com` | Trusted HTTPS origins behind Caddy |
| `POSTGRES_DB` / `POSTGRES_USER` | `tomato_db` / `tomato` | Database name & role |
| `POSTGRES_PASSWORD` | `openssl rand -hex 24` | Hex-only avoids URL-encoding or Compose `$` issues |
| `REDIS_URL` | `redis://redis:6379/0` | Internal Docker Redis connection (no TLS needed inside bridge network) |
| `ENABLE_EVAL_ENDPOINTS` | `true` *(code default `False`)* | Enables `POST /api/eval/actors` for automated evaluation |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | Exact secret specified in [problem_statement.md](problem_statement.md) |
| `ASGI_SYNC_EXECUTOR_WORKERS` | `8` (`1 GiB` VM) / `12` (`4 GiB+`) *(code default `4`)* | Sync DRF threadpool size inside `ThreadedASGIHandler` |

### Optional / Tuning Variables
| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `DB_CONN_MAX_AGE` | `60` | Persistent DB connection max age (`CONN_HEALTH_CHECKS=True`) |
| `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` | `300` | Replay window for `X-Signature` timestamp |
| `DISPATCH_RADIUS_STEPS_KM` | `3.0,6.0,12.0,25.0` | Expanding Redis GEO search radii |
| `DISPATCH_OFFER_TTL_SECONDS` | `30` | Offer acceptance timeout before expiry/reassignment |
| `DISPATCH_RETRY_BACKOFF_SECONDS` | `5` | Base retry delay when no rider is available (capped at `60s`) |
| `DISPATCH_POLL_INTERVAL_SECONDS` | `0.5` | Idle worker poll interval |
| `DISPATCH_JOB_LEASE_SECONDS` | `60` | Lease duration before a `RUNNING` job becomes reclaimable |
| `DISPATCH_JOB_REAPER_INTERVAL_SECONDS` | `15` | Periodic stale-job sweep interval |
| `DISPATCH_WORKER_AUTOSTART` | `true` | Auto-start dispatch worker thread inside ASGI lifespan |
| `RIDER_HEARTBEAT_TTL_SECONDS` | `60` | Redis heartbeat key TTL before rider is treated as offline |
| `SSE_KEEPALIVE_SECONDS` | `15` | SSE `: keepalive` comment interval |
| `ETA_ROAD_FACTOR` / `ETA_AVG_SPEED_KMH` | `1.3` / `25.0` | Two-leg Haversine ETA constants |
| `LLM_BASE_URL` | `https://api.groq.com/openai/v1/chat/completions` | OpenAI-compatible Chat Completions URL |
| `LLM_API_KEY` | `""` | Groq API key (empty uses deterministic fallback) |
| `LLM_MODEL` | `openai/gpt-oss-20b` | Model identifier (verify against active Groq models) |
| `LLM_TIMEOUT_SECONDS` | `15` | HTTP timeout for LLM calls |

---

## 4. Proxy, Health Check & Security Notes

- `SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")` lets Django recognize HTTPS behind Caddy.
- **`SECURE_SSL_REDIRECT` is intentionally NOT enabled:** Caddy already redirects public HTTP (`:80`) → HTTPS (`:443`). Enabling `SECURE_SSL_REDIRECT` in Django would cause Docker's internal `http://127.0.0.1:8000/health` healthcheck to get `301` and mark `web` unhealthy.
- `collectstatic` is not run (`drf-spectacular` loads Swagger UI assets from CDN; `STATIC_ROOT` is unset).
- Container healthchecks run `SELECT 1` + Redis `PING` (`GET /health`) on `web`, `pg_isready` on `postgres`, `redis-cli ping` on `redis`, and `http://127.0.0.1:2019/config/` on `caddy`.

---

## 5. Legacy / Historical Files

The repository still retains [build.sh](../build.sh) and `MIGRATION_DATABASE_URL` / `RENDER_EXTERNAL_HOSTNAME` handling in `config/settings.py` from the earlier Render Free + Neon Free + Upstash Free prototype (`tomato-0i3x.onrender.com`, retired due to `0.1 vCPU` ceiling and remote TLS latency). Neither is used in the Azure Docker Compose deployment.