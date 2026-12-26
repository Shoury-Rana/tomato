# Tomato Live — Architecture Overview

> Baseline technical reference reflecting the actual implemented and deployed codebase (not an idealized future architecture).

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
| **M1** | Auth & roles (`CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN`) via JWT, validation, uniform error format | Implemented | Tested locally & verified live on Render |
| **M2** | Order state machine (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` + cancellation) & idempotent creation | Implemented | Tested locally & verified live on Render |
| **M3** | Rider location store (Redis GEO) & 60s silent-offline detection | Implemented | Tested locally; ingestion & dispatch verified live |
| **M4** | Async dispatch on `READY`, 30s offer TTL, reassignment, zero double assignment, capacity invariants | Implemented | Concurrency tests + 100r/300o local benchmark; live async offer verified on Render |
| **M5** | Live SSE tracking with rider location, order status, and dynamic two-leg ETA | Implemented | Verified locally (2 subscribers + keepalive) & live on Render (9 events in order) |
| **M6** | Signed HMAC-SHA256 payment webhooks, replay rejection, idempotent processing, payment-gated accept | Implemented | Tested locally (incl. concurrent duplicates) & verified live on Render |
| **M7** | AI support (`POST /api/support/ask`) grounded via tool calls + delay classifier | Implemented | Mocked LLM & fallback tested locally; **live Groq tool-calling verified on Render** |
| **G1** | Integration tests for dispatch race conditions | Implemented | Passing in [tests_concurrency.py](../apps/dispatch/tests_concurrency.py) & [tests_audit.py](../apps/dispatch/tests_audit.py) |
| **G2** | Simulator script (`100` riders, `200+` orders) | Implemented | [scripts/simulate.py](../scripts/simulate.py) (local 100r/300o benchmark executed via scratch harness) |
| **Bonus** | Route batching (2 orders), surge-aware assignment, rate limiting | **Not implemented** | Intentionally deferred (note: `capacity=2` multi-order holding *is* supported at the data model/dispatch level) |

---

## 3. High-Level Architecture

Tomato Live is a **modular Django monolith** served as a **single Uvicorn ASGI process** (`--workers 1`).

```mermaid
flowchart LR
    Clients["Customers / Restaurants / Riders / Eval Harness"] --> Uvicorn["Uvicorn ASGI (--workers 1)"]
    Uvicorn --> Handler["ThreadedASGIHandler (config/asgi.py)"]
    Handler -- "async coroutine" --> SSE["GET /api/orders/:id/track<br/>(order_track_sse_view)"]
    Handler -- "bounded ThreadPoolExecutor<br/>(thread_sensitive=False)" --> DRF["Django + DRF Sync API Views"]
    DRF --> PG["PostgreSQL (Neon)<br/>Orders, Events, Riders, Offers,<br/>DispatchJobs, PaymentEvents"]
    DRF --> Redis["Redis (Upstash)<br/>riders:geo + rider:hb:&lt;id&gt; (EX 60)"]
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

| Layer | Technology | Version (`pyproject.toml`) | Why Selected |
| :--- | :--- | :--- | :--- |
| Language | Python | `>=3.15` (`3.15.2` local) | Required project environment via `uv` |
| Web / API | Django + DRF | `django>=6.1.4`, `djangorestframework>=3.18.3` | Mature ORM transactions, row locking, migrations, serializers, permissions |
| Auth | SimpleJWT | `djangorestframework-simplejwt>=5.5.1` | Stateless Bearer JWT auth with custom `role` claim |
| API Docs | `drf-spectacular` | `>=0.30.0` | Auto-generated OpenAPI 3 schema (`/api/schema`) and Swagger UI (`/docs`) |
| ASGI Server | Uvicorn | `uvicorn[standard]>=0.58.0` | Serves async SSE streams alongside DRF HTTP traffic in one process |
| Primary DB | PostgreSQL (`psycopg[binary]`) | `>=3.3.11` | `SELECT ... FOR UPDATE SKIP LOCKED`, partial unique constraints, `CHECK` constraints |
| Geo / Heartbeat Store | Redis | `redis>=8.2.1` | `GEOADD`/`GEOSEARCH` + `EX 60` TTL heartbeat keys for 5s rider pings |
| Background Queue | PostgreSQL `DispatchJob` table | Built-in | Transactional enqueue with order updates, delayed `run_at`, zero idle Redis command burn |
| Realtime Streaming | Async SSE + `asyncio.Queue` hub | Built-in | Unidirectional server→client updates over HTTP; zero extra Upstash Pub/Sub commands on 1 worker |
| AI HTTP Client | `httpx` | `>=0.29.0` | Lightweight OpenAI-compatible REST tool-calling without heavy SDK bloat |
| Env Loading | `python-dotenv` | `>=1.2.4` | Loads local `.env` in [config/settings.py](../config/settings.py) |

See [DECISIONS_AND_TRADEOFFS.md](DECISIONS_AND_TRADEOFFS.md) for rejected alternatives and trade-offs.

---

## 5. Application and Module Responsibilities

| Path | Responsibility |
| :--- | :--- |
| [config/settings.py](../config/settings.py) | Environment-driven DB/Redis/JWT/OpenAPI/dispatch/ETA/LLM/eval configuration |
| [config/asgi.py](../config/asgi.py) | `ThreadedASGIHandler` (bounded sync executor) + ASGI lifespan start/stop for dispatch worker |
| [config/urls.py](../config/urls.py) | Root URL routing (`/admin/`, `/health`, `/api/schema`, `/docs`, `/api/*`) |
| [apps/common/](../apps/common/exceptions.py) | Uniform error envelope (`api_exception_handler`, `AppAPIError`, `error_response`), role permissions, Haversine/ETA math, `/health` probe |
| [apps/accounts/](../apps/accounts/models.py) | UUID-keyed custom `User`, `Customer`, `Restaurant`, `Rider` (capacity & reservation constraints), JWT endpoints, flag-gated `POST /api/eval/actors` |
| [apps/orders/](../apps/orders/state_machine.py) | `Order`, `OrderEvent`, idempotent order creation, role-checked state machine, atomic `DispatchJob` enqueue on `READY` |
| [apps/payments/](../apps/payments/views.py) | `PaymentEvent`, HMAC-SHA256 `X-Signature` verifier with replay tolerance, idempotent duplicate `event_id` handling, atomic `PLACED → ACCEPTED` transition |
| [apps/tracking/](../apps/tracking/geo.py) | Redis GEO store (`riders:geo`, `rider:hb:<id>`), two-leg ETA calculator, thread-safe `OrderEventHub`, async SSE endpoint |
| [apps/dispatch/](../apps/dispatch/services.py) | `DispatchOffer`, `DispatchJob`, `SKIP LOCKED` worker with lease recovery, atomic offer reservation/accept/reject/expire, `run_dispatcher` command |
| [apps/support/](../apps/support/llm.py) | Read-only order/timeline/ETA tools, deterministic delay classifier (11 reason codes), OpenAI-compatible tool-calling client (`httpx`) with deterministic fallback |
| [scripts/simulate.py](../scripts/simulate.py) | Standalone async load simulator for moving riders and concurrent orders |

---

## 6. Request Lifecycle and Background Processing

1. **Incoming HTTP/SSE request** arrives at Uvicorn (`--workers 1`).
2. **`config/asgi.py` `application()`** routes `lifespan` events to executor + dispatch worker startup/shutdown and all HTTP/SSE requests to `ThreadedASGIHandler`.
3. **Async views** (`order_track_sse_view` at `GET /api/orders/:id/track`) execute directly on the `asyncio` event loop without occupying a threadpool worker.
4. **Synchronous DRF views** execute via `sync_to_async(_run_sync_with_db_cleanup, thread_sensitive=False, executor=_get_sync_executor())`. The `_run_sync_with_db_cleanup` wrapper runs `close_old_connections()` in a `finally` block so worker threads never retain stale DB connections.
5. **Why `ThreadedASGIHandler` exists:** Django 6.1's default `BaseHandler._get_response_async()` wraps sync views and `response.render()` with `thread_sensitive=True`, which serializes *all* DRF requests onto a single thread under Uvicorn. Overriding `_get_response_async` unlocks bounded parallelism (`ASGI_SYNC_EXECUTOR_WORKERS`, default `4` on Render Free) while keeping a single process for the in-memory SSE hub.
6. **Background dispatch:** Runs in a single daemon thread (`tomato-dispatch-worker`) started during `lifespan.startup`. It polls `dispatch_jobs` using `SELECT ... FOR UPDATE SKIP LOCKED` with a `60s` lease, recovers stale `RUNNING` jobs on startup and every `15s`, and wakes immediately when `transaction.on_commit(notify_worker)` fires after an order becomes `READY`.

---

## 7. Component Interactions

- **API ↔ PostgreSQL:** ACID transactions for order creation, payment webhook processing, status transitions, dispatch job enqueueing, offer acceptance, and capacity updates.
- **API ↔ Redis:** `POST /api/riders/:id/location` writes `GEOADD riders:geo` and `SET rider:hb:<id> EX 60` in a single non-transactional pipeline. `GET /api/orders/:id/track` and `POST /api/support/ask` read `rider:hb:<id>` for live ETA computation.
- **Dispatch Worker ↔ PostgreSQL & Redis:** Claims `DispatchJob` from Postgres, queries Redis `GEOSEARCH` + `MGET` across expanding radii (`3.0, 6.0, 12.0, 25.0 km`), lazily evicts stale members via `ZREM`, reserves `rider.reserved_orders_count` inside Postgres, and creates `DispatchOffer` + `EXPIRE_OFFER` job.
- **API/Worker ↔ Event Hub ↔ SSE:** Status transitions, offer assignments, and rider location pings call `event_hub.publish(...)` (thread-safe via `loop.call_soon_threadsafe`) to push events into per-subscriber `asyncio.Queue` instances held by active SSE generators.

---

## 8. Deployment Architecture

- **Web / ASGI Host:** Render Free (`https://tomato-0i3x.onrender.com/`), single instance, `--workers 1`.
- **Database:** Neon Free PostgreSQL (pooled `-pooler.` URL for runtime `DATABASE_URL`; optional direct URL via `MIGRATION_DATABASE_URL` during `build.sh`).
- **Redis:** Upstash Free Redis (`rediss://` TLS URL via `REDIS_URL`).
- **Python Packaging:** `build.sh` installs `uv` if absent, installs managed Python 3.15 into `$PWD/.uv-python` (so Render ships the interpreter inside the runtime artifact), runs `uv sync --frozen --link-mode=copy`, and runs `manage.py migrate --noinput`.
- **LLM Provider:** Groq OpenAI-compatible endpoint (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`), confirmed active on Render via live `mode=llm_tool_calling` response.

---

## 9. Current Architectural Limitations and Assumptions

- **Single-process event hub:** `OrderEventHub` is in-memory. Scaling to multiple Uvicorn workers or multiple Render instances requires swapping it for a shared pub/sub broker (e.g., Redis Pub/Sub).
- **Single dispatch worker thread:** One thread processes `DispatchJob` rows sequentially within the web process (though `SKIP LOCKED` and leases already allow multiple workers safely).
- **No Redis cache for rider ownership/active orders:** Every 5s rider location ping executes 1 JWT user lookup, 1 `Rider` lookup, and 1 active `Order` query against PostgreSQL.
- **No rate limiting:** Not implemented (listed as Bonus in the problem statement).
- **Note on existing README discrepancy:** [README.md](../README.md) lists `uv run python manage.py test` and `uv run uvicorn ...` as local commands, while the Render deployment start command uses `.venv/bin/uvicorn ...` directly to avoid Render's `UV_PYTHON_PREFERENCE=only-system` conflict. Also, `README.md` does not yet mention `MIGRATION_DATABASE_URL` or `ASGI_SYNC_EXECUTOR_WORKERS`.
- **No `STATIC_ROOT` / `collectstatic`:** `drf-spectacular` loads Swagger UI assets from CDN; Django admin static assets are not collected.

---

## 10. Documentation Index

- [DATA_MODEL.md](DATA_MODEL.md) — Models, fields, constraints, indexes, ER diagram
- [API_REFERENCE.md](API_REFERENCE.md) — Every endpoint, auth rules, exact eval contracts, SSE protocol
- [CORE_FLOWS.md](CORE_FLOWS.md) — Step-by-step workflows and Mermaid sequence diagrams
- [CONCURRENCY_AND_DISPATCH.md](CONCURRENCY_AND_DISPATCH.md) — `SKIP LOCKED`, leases, capacity reservations, lock ordering
- [REALTIME_AND_LOCATION.md](REALTIME_AND_LOCATION.md) — Redis GEO, 60s heartbeat, ETA math, `OrderEventHub`, SSE
- [AI_SUPPORT.md](AI_SUPPORT.md) — Tools, LLM integration, grounding, fallback, delay classifier
- [DEPLOYMENT_AND_CONFIGURATION.md](DEPLOYMENT_AND_CONFIGURATION.md) — Render, Neon, Upstash, `build.sh`, env vars
- [TESTING_AND_BASELINE.md](TESTING_AND_BASELINE.md) — Test suite, local 100r/300o benchmark, live Render verification
- [DECISIONS_AND_TRADEOFFS.md](DECISIONS_AND_TRADEOFFS.md) — Architectural decision records and trade-offs
- [FUTURE_OPTIMIZATION_BASELINE.md](FUTURE_OPTIMIZATION_BASELINE.md) — Observed bottlenecks and ranked optimization directions
