# Tomato Live — Architectural Decisions and Trade-Offs

Documents the engineering decisions implemented in the codebase, alternatives considered, and conditions that would justify reconsidering each choice.

---

## 1. Django + DRF (instead of FastAPI)
- **Selected:** Django 6.1 + Django REST Framework + SimpleJWT + `drf-spectacular`.
- **Why:** Built-in ORM migrations, `transaction.atomic()`, `select_for_update(skip_locked=True)`, `CheckConstraint`, and partial `UniqueConstraint` accelerate concurrency-safe backend delivery.
- **Trade-offs:** Higher per-request overhead and Django ASGI's default `thread_sensitive=True` serialization (solved by `ThreadedASGIHandler`).
- **Reconsider if:** Pure async throughput on minimal CPU becomes the primary constraint without needing Django ORM/admin.

## 2. Uvicorn + Custom `ThreadedASGIHandler`
- **Selected:** Uvicorn ASGI subclassing `ASGIHandler` ([config/asgi.py](../config/asgi.py)) to run sync views and `response.render()` with `thread_sensitive=False` on a bounded `ThreadPoolExecutor`.
- **Why:** **Measured bottleneck** — Django 6.1's default `ASGIHandler` serialized all DRF requests onto a single thread, causing `296` timeouts in the initial local `100r/300o` benchmark.
- **Trade-offs:** Overrides internal `_get_response_async` (re-check on major Django upgrades); assumes stateless JWT DRF views.

## 3. Single Uvicorn Worker (`--workers 1`)
- **Selected:** `--workers 1` in `Dockerfile` and local runs.
- **Why:** Keeps in-memory `OrderEventHub` consistent across all requests and SSE streams, starts exactly one dispatch worker thread, and fits neatly within 1 GiB VM RAM.
- **Reconsider if:** Scaling horizontally across multiple workers/VMs with Redis Pub/Sub enabled for SSE fan-out.

## 4. Bounded `ThreadPoolExecutor` for Sync Views
- **Selected:** `ThreadPoolExecutor(max_workers=ASGI_SYNC_EXECUTOR_WORKERS)` (code default `4`; `8` on 1 GiB Azure VM; `12` in local high-load tests) with explicit `close_old_connections()` cleanup.
- **Why:** Bounds concurrent PostgreSQL backends while removing single-thread serialization.

## 5. PostgreSQL-Backed `DispatchJob` Queue (instead of Celery / RQ)
- **Selected:** Transactional outbox table `dispatch_jobs` claimed via `SELECT ... FOR UPDATE SKIP LOCKED`, leases (`locked_at`, `locked_by`), and an in-process wake `threading.Event`.
- **Why:** Guarantees atomic enqueue with order state transitions, handles delayed `EXPIRE_OFFER` jobs via `run_at`, avoids extra broker/worker services on a 1 GiB VM, and supports deterministic unit testing (`process_one_job()`).
- **Trade-offs:** Idle polling queries local Postgres every `0.5s` (negligible on co-located loopback Postgres).

## 6. In-Memory `asyncio.Queue` for Realtime Events
- **Selected:** `OrderEventHub` (`maxsize=100`, drop-oldest).
- **Why:** Sub-millisecond fan-out and zero serialization overhead on a single Uvicorn worker.
- **Trade-offs:** Single-process only; in-flight events are lost on restart (mitigated by sending a fresh DB/Redis `snapshot` on reconnect).

## 7. Redis GEO (instead of PostGIS / GeoDjango)
- **Selected:** Redis `GEOADD` / `GEOSEARCH` (`riders:geo`) + `EX 60` heartbeat keys (`rider:hb:<id>`).
- **Why:** Offloads 5s rider location writes from PostgreSQL, handles silent-offline detection natively via TTL, and avoids GDAL/GEOS native dependencies on Python 3.15.
- **Trade-offs:** Lazy `ZREM` cleanup runs when `GEOSEARCH` visits stale members.

## 8. Server-Sent Events (instead of WebSockets)
- **Selected:** Async `StreamingHttpResponse` returning `text/event-stream` with `Authorization: Bearer <token>`.
- **Why:** Order tracking is strictly server → client; works cleanly over HTTP/1.1 & HTTP/2 reverse proxies without WebSocket upgrades or Django Channels.
- **Trade-offs:** Browser native `EventSource` cannot send custom `Authorization` headers (intentional Bearer-only auth choice).

## 9. Single Azure VM + Docker Compose (replacing Render + Neon + Upstash)
- **Selected:** Self-hosted `postgres:17-alpine`, `redis:8-alpine`, `web`, and `caddy:2-alpine` on a single Azure for Students `Standard_B2ats_v2` VM (`Malaysia West`, 2 vCPU AMD, 1 GiB RAM + 2 GiB swapfile, `64 GiB P6` SSD, Static IPv4 `~$3.65/mo`).
- **Why:** Earlier Render Free (`0.1 vCPU`) + Neon Free + Upstash Free hit hard CPU/latency ceilings (`12.09 req/s`, `116/300` delivered in `120s`). Co-locating all 4 services inside one Docker bridge network cuts DB/Redis RTT from remote TLS milliseconds to `<1 ms` loopback, eliminates free-tier command caps and autosuspend, and stays near `$3.65/mo` against `$100` student credit.
- **Alternatives considered:** `Standard_B2als_v2` (4 GiB RAM, `~$35/mo` with IP in `Malaysia West` — faster headroom, higher credit burn); `Standard_B2ats_v2` + Azure PostgreSQL Flexible Server `B1ms` (upgrade path if VM RAM ever gets tight).
- **Reconsider if:** Sustained traffic requires horizontal scaling or zero-downtime managed DB backups.

## 10. Caddy TLS (`flush_interval -1`) + Cloudflare DNS-Only
- **Selected:** Caddy 2 (`caddy:2-alpine`) with automatic Let's Encrypt HTTPS, `flush_interval -1`, no `encode gzip`, directory bind-mount (`./caddy:/etc/caddy:ro`), and Cloudflare `A` record set to **DNS only (grey cloud)**.
- **Why:** Eliminates proxy SSE buffering, avoids Cloudflare Free Bot Fight Mode falsely challenging automated API evaluators/webhooks, and avoids Cloudflare's ~100s read timeout on long-lived SSE streams.
- **Trade-offs:** Origin IP receives direct internet scanner probes (mitigated by minimal container surface, `DEBUG=false`, closed DB/Redis/app ports, and optional Caddy path allowlisting).

## 11. Pure-Python `psycopg` + `libpq5` & Pinned `postgres:17-alpine`
- **Selected:** Keep `pyproject.toml` untouched (`psycopg>=3.3.11`) and install `libpq5` in `Dockerfile`; pin `postgres:17-alpine`.
- **Why:** Pure-Python `psycopg` fails at runtime without `libpq5`, and PostgreSQL 18/19 changed the `PGDATA` volume layout compared to PostgreSQL 17.
- **Reconsider if:** Switching `pyproject.toml` to `psycopg[binary]>=3.3.11` later (removes `libpq5` APT install and uses the Cython accelerator).

## 12. Provider-Agnostic OpenAI-Compatible LLM Integration
- **Selected:** `httpx` calling `LLM_BASE_URL` (Groq default, `LLM_MODEL` default `openai/gpt-oss-20b`) with `tool_choice="required"` on turn 1 + deterministic fallback.
- **Why:** Lightweight REST client without heavy SDKs, stays resilient if credentials are absent or upstream rate-limits, and updates away from Groq's retired `llama-3.1-8b-instant` (Aug 16, 2026).

## 13. UUIDv4 Identifiers & Database-Level Concurrency Protections
- **Selected:** UUIDv4 PKs across all models; partial unique constraint (`one_accepted_offer_per_order`), unique `(order, rider)`, `CHECK` constraints on `active_orders_count` and `reserved_orders_count`, canonical lock order (`Order → Rider → DispatchOffer`), deferred exceptions on late/expired accepts, and `SKIP LOCKED` job leases with `locked_by` fencing tokens.
- **Reconsider:** Never remove the DB invariants; any future optimization must preserve them.