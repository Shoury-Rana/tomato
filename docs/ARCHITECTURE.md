# Tomato Live — Architecture Overview

> Baseline technical reference reflecting the actual implemented and deployed Azure Docker Compose codebase.

## Table of Contents

1. [Purpose and Problem Statement](#1-purpose-and-problem-statement)
2. [Requirements and Implementation Status](#2-requirements-and-implementation-status)
3. [High-Level Architecture](#3-high-level-architecture)
4. [Technology Stack](#4-technology-stack)
5. [Application and Module Responsibilities](#5-application-and-module-responsibilities)
6. [Request Lifecycle and Background Processing](#6-request-lifecycle-and-background-processing)
7. [Component Interactions](#7-component-interactions)
8. [Deployment Architecture](#8-deployment-architecture)
9. [Current Architectural Limitations and Assumptions](#9-current-architectural-limitations-and-assumptions)
10. [Documentation Index](#10-documentation-index)

---

## 1. Purpose and Problem Statement

Tomato Live is an order dispatch and live delivery tracking backend built for the hackathon problem defined in [problem_statement.md](problem_statement.md). When a restaurant marks a paid order `READY`, the backend must asynchronously offer it to the nearest online rider with available capacity, prevent double assignment and capacity overflow under concurrency, ingest high-frequency rider location pings (every 5 seconds), stream live location/status/ETA updates over Server-Sent Events (SSE), verify signed payment webhooks idempotently, and answer customer support questions strictly from real order data via tool calls.

---

## 2. Requirements and Implementation Status

| ID | Requirement | Status | Verification Scope |
| :--- | :--- | :--- | :--- |
| **M1** | Auth & roles (`CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN`) via JWT, validation, uniform error format | Implemented | Tested locally & verified live on Azure |
| **M2** | Order state machine (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` + cancellation) & idempotent creation | Implemented | Tested locally & verified live on Azure |
| **M3** | Rider location store (Redis GEO) & 60s silent-offline detection | Implemented | Tested locally & verified live on Azure |
| **M4** | Async dispatch on `READY`, 30s offer TTL, reassignment, zero double assignment, capacity invariants | Implemented | Concurrency tests + local benchmark + live Azure `test_suite.py` |
| **M5** | Live SSE tracking with rider location, order status, and dynamic two-leg ETA | Implemented | Verified locally & live on Azure (Caddy `flush_interval -1`) |
| **M6** | Signed HMAC-SHA256 payment webhooks, replay rejection, idempotent processing, payment-gated accept | Implemented | Tested locally (incl. concurrent duplicates) & verified live on Azure |
| **M7** | AI support (`POST /api/support/ask`) grounded via tool calls + delay classifier | Implemented | Mocked LLM & fallback tested locally; live Groq tool-calling verified |
| **G1** | Integration tests for dispatch race conditions | Implemented | Passing across 24 tests in [apps/dispatch/](../apps/dispatch/tests_concurrency.py) |
| **G2** | Simulator script (`100` riders, `200+` orders) | Implemented | [scripts/simulate.py](../scripts/simulate.py) & [scripts/test_suite.py](../scripts/test_suite.py) |
| **Bonus** | Route batching (2 orders), surge-aware assignment, rate limiting | **Not implemented** | Intentionally deferred (`capacity=2` multi-order holding *is* supported at the data model/dispatch level) |

---

## 3. High-Level Architecture

Tomato Live is a **modular Django monolith** served as a **single Uvicorn ASGI process** (`--workers 1`) behind Caddy TLS, co-located with PostgreSQL 17 and Redis 8 inside a single Azure VM via Docker Compose.

```mermaid
flowchart LR
    Clients["Customers / Restaurants / Riders / Eval Harness"] -->|"HTTPS :443<br/>(Cloudflare DNS only)"| Caddy["Caddy 2 (caddy:2-alpine)<br/>Let's Encrypt TLS + flush_interval -1"]
    Caddy -->|"internal HTTP :8000"| Uvicorn["Uvicorn ASGI (--workers 1)"]
    Uvicorn --> Handler["ThreadedASGIHandler (config/asgi.py)"]
    Handler -- "async coroutine" --> SSE["GET /api/orders/:id/track<br/>(order_track_sse_view)"]
    Handler -- "bounded ThreadPoolExecutor<br/>(thread_sensitive=False)" --> DRF["Django + DRF Sync API Views"]
    DRF --> PG["PostgreSQL 17 (postgres:17-alpine)<br/>Orders, Events, Riders, Offers,<br/>DispatchJobs, PaymentEvents"]
    DRF --> Redis["Redis 8 (redis:8-alpine)<br/>riders:geo + rider:hb:&lt;id&gt; (EX 60)"]
    DRF -- "atomic tx enqueue on READY" --> PG
    DRF -- "transaction.on_commit wake" --> Worker["Dispatch Worker Thread<br/>(apps/dispatch/worker.py)"]
    Worker -- "SKIP LOCKED + lease" --> PG
    Worker -- "GEOSEARCH + MGET" --> Redis
    DRF -- "publish" --> Hub["OrderEventHub<br/>(in-memory asyncio.Queue)"]
    Worker -- "publish" --> Hub
    Hub --> SSE
    SSE --> Clients
    DRF -- "httpx tool-calling" --> LLM["OpenAI-Compatible LLM API<br/>(Groq default) + Deterministic Fallback"]
```

---

## 4. Technology Stack

| Layer | Technology | Version | Why Selected |
| :--- | :--- | :--- | :--- |
| Language | Python | `>=3.15` (`python:3.15-slim` standard CPython) | Required project runtime via `uv` (`0.14`) |
| Web / API | Django + DRF | `django>=6.1.4`, `djangorestframework>=3.18.3` | Mature ORM transactions, row locking, migrations, serializers, permissions |
| Auth | SimpleJWT | `djangorestframework-simplejwt>=5.5.1` | Stateless Bearer JWT auth with custom `role` claim |
| API Docs | `drf-spectacular` | `>=0.30.0` | Auto-generated OpenAPI 3 schema (`/api/schema`) and Swagger UI (`/docs`) |
| Reverse Proxy / TLS | Caddy | `caddy:2-alpine` | Automatic Let's Encrypt HTTPS and unbuffered SSE (`flush_interval -1`) |
| ASGI Server | Uvicorn | `uvicorn[standard]>=0.58.0` | Serves async SSE streams alongside DRF HTTP traffic in one process |
| Primary DB | PostgreSQL (`psycopg`, pure-Python + `libpq5`) | `postgres:17-alpine`, `psycopg>=3.3.11` | `SELECT ... FOR UPDATE SKIP LOCKED`, partial unique constraints, `CHECK` constraints |
| Geo / Heartbeat Store | Redis | `redis:8-alpine`, `redis>=8.2.1` | `GEOADD`/`GEOSEARCH` + `EX 60` TTL heartbeat keys for 5s rider pings |
| Background Queue | PostgreSQL `DispatchJob` table | Built-in | Transactional enqueue with order updates, delayed `run_at`, zero extra broker service |
| Realtime Streaming | Async SSE + `asyncio.Queue` hub | Built-in | Unidirectional server→client updates over HTTP on 1 worker |
| AI HTTP Client | `httpx` | `>=0.29.0` | Lightweight OpenAI-compatible REST tool-calling without heavy SDK bloat |
| Env Loading | `python-dotenv` | `>=1.2.4` | Loads local `.env` in [config/settings.py](../config/settings.py) |

See [DECISIONS_AND_TRADEOFFS.md](DECISIONS_AND_TRADEOFFS.md) for rejected alternatives and trade-offs.

---

## 5. Application and Module Responsibilities

| Path | Responsibility |
| :--- | :--- |
| [config/settings.py](../config/settings.py) | Env-driven DB/Redis/JWT/OpenAPI/dispatch/ETA/LLM/eval configuration, `SECURE_PROXY_SSL_HEADER`, `CSRF_TRUSTED_ORIGINS` |
| [config/asgi.py](../config/asgi.py) | `ThreadedASGIHandler` (bounded sync executor) + ASGI lifespan start/stop for dispatch worker |
| [config/urls.py](../config/urls.py) | Root URL routing (`/admin/`, `/health`, `/api/schema`, `/docs`, `/api/*`) and JSON `404`/`500` handlers for `/api/*` |
| [apps/common/](../apps/common/exceptions.py) | Uniform error envelope (`api_exception_handler`, `AppAPIError`, `error_response`), role permissions, Haversine/ETA math, `/health` probe |
| [apps/accounts/](../apps/accounts/models.py) | UUID-keyed custom `User`, `Customer`, `Restaurant`, `Rider` (capacity & reservation constraints), JWT endpoints, flag-gated `POST /api/eval/actors` |
| [apps/orders/](../apps/orders/state_machine.py) | `Order`, `OrderEvent`, idempotent order creation, role-checked state machine, atomic `DispatchJob` enqueue on `READY` |
| [apps/payments/](../apps/payments/views.py) | `PaymentEvent`, HMAC-SHA256 `X-Signature` verifier with replay tolerance, idempotent duplicate `event_id` handling, atomic `PLACED → ACCEPTED` transition |
| [apps/tracking/](../apps/tracking/geo.py) | Redis GEO store (`riders:geo`, `rider:hb:<id>`), two-leg ETA calculator, thread-safe `OrderEventHub`, async SSE endpoint |
| [apps/dispatch/](../apps/dispatch/services.py) | `DispatchOffer`, `DispatchJob`, `SKIP LOCKED` worker with lease recovery, atomic offer reservation/accept/reject/expire, `run_dispatcher` command |
| [apps/support/](../apps/support/llm.py) | Read-only order/timeline/ETA tools, deterministic delay classifier (11 reason codes), OpenAI-compatible tool-calling client (`httpx`) with deterministic fallback |
| [Dockerfile](../Dockerfile), [docker-compose.yml](../docker-compose.yml), [docker/entrypoint.sh](../docker/entrypoint.sh), [caddy/Caddyfile](../caddy/Caddyfile) | Production containerized deployment stack with automatic migrations, Caddy HTTPS, and internal-only DB/Redis |
| [scripts/reset_state.sh](../scripts/reset_state.sh) | Safe wipe of all 9 app tables + Redis DB flush while preserving migrations and TLS certificates |
| [scripts/simulate.py](../scripts/simulate.py), [scripts/test_suite.py](../scripts/test_suite.py), [scripts/compare_reports.py](../scripts/compare_reports.py) | Load simulator, full end-to-end verification suite, and report comparator |

---

## 6. Request Lifecycle and Background Processing

1. **Incoming HTTPS/SSE request** terminates TLS at **Caddy** (`:443`), which sets `X-Forwarded-Proto: https` and proxies to `web:8000` with `flush_interval -1` (no response buffering).
2. **`config/asgi.py` `application()`** routes `lifespan` events to executor + dispatch worker startup/shutdown and all HTTP/SSE requests to `ThreadedASGIHandler`.
3. **Async views** (`order_track_sse_view` at `GET /api/orders/:id/track`) execute directly on the `asyncio` event loop without occupying a threadpool worker.
4. **Synchronous DRF views** execute via `sync_to_async(_run_sync_with_db_cleanup, thread_sensitive=False, executor=_get_sync_executor())`, closing stale DB connections in a `finally` block.
5. **Why `ThreadedASGIHandler` exists:** Django 6.1's default `BaseHandler._get_response_async()` wraps sync views and `response.render()` with `thread_sensitive=True`, serializing *all* DRF requests onto a single thread under Uvicorn. Overriding `_get_response_async` enables bounded parallelism (`ASGI_SYNC_EXECUTOR_WORKERS`) while keeping a single process for the in-memory SSE hub.
6. **Background dispatch:** Runs in a single daemon thread (`tomato-dispatch-worker`) started during `lifespan.startup`. It polls `dispatch_jobs` using `SELECT ... FOR UPDATE SKIP LOCKED` with a `60s` lease, recovers stale `RUNNING` jobs on startup and every `15s`, and wakes immediately when `transaction.on_commit(notify_worker)` fires after an order becomes `READY`.

---

## 7. Component Interactions

- **API ↔ PostgreSQL:** ACID transactions inside the private Docker bridge network (`<1 ms` RTT) for orders, payment events, status transitions, dispatch jobs, offer acceptance, and rider capacity updates.
- **API ↔ Redis:** `POST /api/riders/:id/location` writes `GEOADD riders:geo` and `SET rider:hb:<id> EX 60` in a single non-transactional pipeline. `GET /api/orders/:id/track` and `POST /api/support/ask` read `rider:hb:<id>` for live ETA computation.
- **Dispatch Worker ↔ PostgreSQL & Redis:** Claims `DispatchJob` from Postgres, queries Redis `GEOSEARCH` + `MGET` across expanding radii (`3.0, 6.0, 12.0, 25.0 km`), lazily evicts stale members via `ZREM`, reserves `rider.reserved_orders_count` inside Postgres, and creates `DispatchOffer` + `EXPIRE_OFFER` job.
- **API/Worker ↔ Event Hub ↔ SSE:** Status transitions, offer assignments, and rider location pings call `event_hub.publish(...)` (thread-safe via `loop.call_soon_threadsafe`) to push events into per-subscriber `asyncio.Queue` instances held by active SSE generators.

---

## 8. Deployment Architecture

- **Host:** Single Azure for Students VM (`Standard_B2ats_v2`, 2 vCPU AMD, 1 GiB RAM + 2 GiB swapfile, `Ubuntu Server 24.04 LTS x64`, `Malaysia West`, `64 GiB P6` Premium SSD LRS, Standard Static IPv4).
- **Domain & DNS:** `https://tomato.shouryrana.com` via Cloudflare Registrar (**DNS only / grey cloud** so Caddy manages Let's Encrypt HTTP-01 TLS directly and SSE is never proxied/buffered).
- **Containers (Docker Compose):** `caddy:2-alpine` (only container exposing `80`/`443`), `web` (`python:3.15-slim` + `uv:0.14` + `libpq5`, non-root `appuser`, automatic `migrate --noinput` entrypoint, Uvicorn `--workers 1`), `postgres:17-alpine` (memory-tuned for 1 GiB host), and `redis:8-alpine` (`--maxmemory 96mb`).
- **LLM Provider:** Groq OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` defaulting to `openai/gpt-oss-20b`).
- *(Legacy Render script `build.sh` and `MIGRATION_DATABASE_URL` remain in the repo for reference only and are unused in Docker Compose.)*

---

## 9. Current Architectural Limitations and Assumptions

- **Single-process event hub:** `OrderEventHub` is in-memory. Scaling to multiple Uvicorn workers or multiple hosts requires swapping it for a shared pub/sub broker (e.g., Redis Pub/Sub).
- **Single dispatch worker thread:** One thread processes `DispatchJob` rows sequentially within the web process (though `SKIP LOCKED` and leases already allow multiple workers safely).
- **1 GiB host RAM:** `Standard_B2ats_v2` relies on memory tuning (`postgres` `shared_buffers=64MB`, `redis` `maxmemory=96mb`, `ASGI_SYNC_EXECUTOR_WORKERS=8`) plus a 2 GiB swapfile to absorb bursts safely.
- **No Redis cache for rider ownership/active orders:** Every 5s rider location ping executes 1 JWT user lookup, 1 `Rider` lookup, and 1 active `Order` query against PostgreSQL.
- **No rate limiting:** Not implemented (listed as Bonus in the problem statement); `POST /api/eval/actors` is intentionally public when `ENABLE_EVAL_ENDPOINTS=true`.
- **No `STATIC_ROOT` / `collectstatic`:** `drf-spectacular` loads Swagger UI assets from CDN; Django admin static assets are not collected.

---

## 10. Documentation Index

- [DATA_MODEL.md](DATA_MODEL.md) — Models, fields, constraints, indexes, ER diagram
- [API_REFERENCE.md](API_REFERENCE.md) — Every endpoint, auth rules, exact eval contracts, SSE protocol
- [CORE_FLOWS.md](CORE_FLOWS.md) — Step-by-step workflows and Mermaid sequence diagrams
- [CONCURRENCY_AND_DISPATCH.md](CONCURRENCY_AND_DISPATCH.md) — `SKIP LOCKED`, leases, capacity reservations, lock ordering
- [REALTIME_AND_LOCATION.md](REALTIME_AND_LOCATION.md) — Redis GEO, 60s heartbeat, ETA math, `OrderEventHub`, SSE
- [AI_SUPPORT.md](AI_SUPPORT.md) — Tools, LLM integration, grounding, fallback, delay classifier
- [DEPLOYMENT_AND_CONFIGURATION.md](DEPLOYMENT_AND_CONFIGURATION.md) — Azure VM, Docker Compose, Caddy TLS, Cloudflare DNS, env vars
- [OPS_WALKTHROUGH.md](OPS_WALKTHROUGH.md) — Day-to-day ops: SSH, logs, redeploys, DB reset, monitoring, billing, teardown
- [TESTING_AND_BASELINE.md](TESTING_AND_BASELINE.md) — 24-test suite, local benchmarks, live Azure & historical Render notes
- [DECISIONS_AND_TRADEOFFS.md](DECISIONS_AND_TRADEOFFS.md) — Architectural decision records and trade-offs
- [FUTURE_OPTIMIZATION_BASELINE.md](FUTURE_OPTIMIZATION_BASELINE.md) — Observed bottlenecks and ranked optimization directions