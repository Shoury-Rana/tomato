# Tomato Live — Architectural Decisions and Trade-Offs

Documents the actual engineering decisions implemented in the codebase, alternatives considered conceptually (not benchmarked unless explicitly stated), and conditions that would justify reconsidering each choice.

---

## 1. Django + DRF (instead of FastAPI)
- **Selected:** Django 6.1 + Django REST Framework + SimpleJWT + `drf-spectacular`.
- **Why:** Starting project was already initialized with Django + DRF; built-in ORM migrations, `transaction.atomic()`, `select_for_update(skip_locked=True)`, `CheckConstraint`, and partial `UniqueConstraint` accelerate concurrency-safe backend delivery.
- **Alternatives considered:** FastAPI (async-native, lighter HTTP stack).
- **Advantages:** Strong DB migration/constraint tooling, batteries-included JWT/OpenAPI, mature ecosystem.
- **Disadvantages / Trade-offs:** Higher per-request overhead and Django ASGI's default `thread_sensitive=True` serialization (which required `ThreadedASGIHandler`).
- **Reconsider if:** Pure async throughput on minimal CPU becomes the primary constraint without needing Django ORM/admin.

## 2. Uvicorn + Custom `ThreadedASGIHandler`
- **Selected:** Uvicorn ASGI with a subclass of `ASGIHandler` ([config/asgi.py](../config/asgi.py)) overriding `_get_response_async()` to run synchronous views and `response.render()` with `thread_sensitive=False` on a bounded `ThreadPoolExecutor`.
- **Why:** **Measured bottleneck** — Django 6.1's default `ASGIHandler` serialized all DRF requests onto a single thread, causing `296` timeouts and `30/237` completion in the local 100r/300o benchmark.
- **Alternatives considered:**
  - Multiple Uvicorn workers (`--workers N`) — rejected because it breaks the in-memory `OrderEventHub` across processes and multiplies RAM/DB connections on Render Free.
  - Custom ASGI/WSGI split (`WsgiToAsgi` or separate WSGI server) — rejected because it adds translation overhead or a second process without solving event-hub sharing.
- **Advantages:** Zero extra dependencies; raised local 100r/300o throughput from `0.16` to `6.69 orders/s` with `0` timeouts while keeping SSE async on the event loop.
- **Disadvantages / Trade-offs:** Relies on overriding an internal Django method (`_get_response_async`), which should be re-checked on major Django upgrades. Assumes DRF views remain stateless (JWT, no reliance on thread-local request sharing).
- **Reconsider if:** Django changes `_get_response_async` internals or the app moves to horizontal multi-worker scaling.

## 3. Single Uvicorn Worker (`--workers 1`)
- **Selected:** `--workers 1` in Render start command and local benchmark.
- **Why:** Keeps `OrderEventHub` consistent across all requests and SSE streams, starts exactly one dispatch worker thread, and respects Render Free memory/CPU limits.
- **Alternatives considered:** Multi-worker Uvicorn (`--workers 2+`).
- **Advantages:** Minimal memory footprint, single dispatch thread, zero Redis Pub/Sub command burn.
- **Disadvantages / Trade-offs:** Bound to one process and one GIL.
- **Reconsider if:** Deployed on multi-core/multi-instance infrastructure with Redis Pub/Sub enabled for SSE fan-out.

## 4. Bounded `ThreadPoolExecutor` for Sync Views
- **Selected:** `ThreadPoolExecutor(max_workers=ASGI_SYNC_EXECUTOR_WORKERS)` (code default `4` for Render Free; benchmarked locally at `20`) with explicit `close_old_connections()` in a `finally` block.
- **Why:** Bounds concurrent DB connections (important for Neon Free) while avoiding single-thread serialization.
- **Alternatives considered:** Unbounded/default `asgiref` executor.
- **Advantages:** Predictable DB connection ceiling and deterministic shutdown (`shutdown(wait=True)`).
- **Disadvantages / Trade-offs:** Too low a value (`4`) can queue requests under heavy burst load on slow remote DBs.
- **Reconsider if:** Deployed against a higher-tier database connection pool or hot endpoints are converted to native async.

## 5. PostgreSQL-Backed `DispatchJob` Queue (instead of Celery / RQ)
- **Selected:** Transactional outbox table `dispatch_jobs` claimed with `SELECT ... FOR UPDATE SKIP LOCKED`, lease columns (`locked_at`, `locked_by`), and an in-process wake `threading.Event`.
- **Why:** Avoids paid separate Render worker containers, avoids Celery/RQ dependency bloat on Python 3.15, guarantees atomic enqueue with order state transitions, supports delayed `EXPIRE_OFFER` jobs via `run_at`, and consumes **zero** Upstash Redis commands while idle.
- **Alternatives considered:** Celery, RQ, Redis Streams/Lists (`LPUSH`/`BRPOP`).
- **Advantages:** Transactional durability, simple deployment, trivial deterministic testing (`process_one_job()`).
- **Disadvantages / Trade-offs:** Idle polling executes a `SELECT` every `0.5s` against PostgreSQL (Neon Free). Single worker thread processes jobs sequentially.
- **Reconsider if:** Dispatch throughput exceeds what a single DB-polling thread can sustain or Neon idle-compute billing becomes an issue.

## 6. In-Memory `asyncio.Queue` for Realtime Events
- **Selected:** `OrderEventHub` (`dict[order_id, list[(loop, asyncio.Queue)]]`, `maxsize=100`, drop-oldest).
- **Why:** Zero extra infrastructure and zero Upstash Redis Pub/Sub quota usage on a single Uvicorn worker.
- **Alternatives considered:** Redis Pub/Sub.
- **Advantages:** Sub-millisecond fan-out, automatic backpressure bounding per subscriber.
- **Disadvantages / Trade-offs:** Does **not** work across multiple workers or instances; events are lost if the server restarts (mitigated by sending a fresh `snapshot` on reconnect).
- **Reconsider if:** Running more than one web worker/replica.

## 7. Redis GEO (instead of PostGIS / Django Geo)
- **Selected:** Redis `GEOADD` / `GEOSEARCH` (`riders:geo`) + `EX 60` heartbeat keys (`rider:hb:<id>`).
- **Why:** Offloads high-frequency 5s rider writes and radius queries from PostgreSQL; TTL handles silent-offline detection natively without cron sweeps.
- **Alternatives considered:** PostGIS / GeoDjango (heavier native GDAL/GEOS dependencies on Python 3.15 + higher DB write load).
- **Advantages:** Fast radius searches, trivial TTL-based offline detection, low Neon write pressure.
- **Disadvantages / Trade-offs:** Eventual consistency between Redis location and PostgreSQL `Order`/`Rider` state; lazy `ZREM` cleanup only runs when a radius query encounters stale members.
- **Reconsider if:** Complex polygon/routing geospatial queries or strict transactional coupling between location and order state are required.

## 8. Server-Sent Events (instead of WebSockets)
- **Selected:** Async `StreamingHttpResponse` returning `text/event-stream` with `Authorization: Bearer <token>`.
- **Why:** Order tracking is strictly **server → client**; SSE works cleanly over standard HTTP/1.1 proxies (Render) without WebSocket upgrade complexity or Django Channels.
- **Alternatives considered:** WebSockets (Django Channels + `channels-redis`).
- **Advantages:** Native to Django 6.1 ASGI, simple framing, standard HTTP auth headers, easy client debugging.
- **Disadvantages / Trade-offs:** Unidirectional only; browser native `EventSource` cannot send custom `Authorization` headers (explicit design decision here to keep Bearer-only auth without query-string tokens).
- **Reconsider if:** Bidirectional real-time client↔server messaging (e.g., live rider ping streaming over the same socket or in-app chat) is required.

## 9. Neon PostgreSQL & Upstash Redis (Free Tiers)
- **Selected:** Neon Free PostgreSQL (pooled runtime URL + optional direct `MIGRATION_DATABASE_URL`) and Upstash Free Redis (`rediss://`).
- **Why:** Zero-cost managed PostgreSQL and Redis supporting TLS and standard `psycopg`/`redis-py` clients for hackathon evaluation.
- **Advantages:** Zero setup overhead, full PostgreSQL constraint/locking semantics, free tier available.
- **Disadvantages / Trade-offs:** Higher network latency (remote TLS), autosuspend/cold starts, connection and monthly command limits.
- **Reconsider if:** Consistent sub-50ms production latency or sustained 50k orders/day throughput is needed.

## 10. Provider-Agnostic OpenAI-Compatible LLM Integration
- **Selected:** `httpx` calling `LLM_BASE_URL` (default Groq) with function calling (`tool_choice="required"` on turn 1) + deterministic fallback.
- **Why:** Avoids heavy vendor SDKs on Python 3.15, works with Groq free tier or any OpenAI-compatible provider, and never crashes or fabricates status if credentials are absent or upstream fails.
- **Advantages:** Minimal dependency footprint, verified working live with Groq (`mode=llm_tool_calling`).
- **Disadvantages / Trade-offs:** No streaming responses or multi-turn memory.
- **Reconsider if:** Provider-specific features (structured outputs, multimodal, streaming) are needed.

## 11. UUIDv4 Identifiers
- **Selected:** `UUIDField(primary_key=True, default=uuid.uuid4)` on all domain models.
- **Why:** Explicit user requirement; avoids enumeration and ID collisions across tests.
- **Advantages:** Safe opaque identifiers, consistent across FKs and API payloads.
- **Disadvantages / Trade-offs:** Slightly larger indexes than 64-bit integers and non-sequential B-tree inserts.
- **Reconsider if:** Index size or insert locality becomes a measurable bottleneck at much higher scale.

## 12. Database-Level Concurrency Protections
- **Selected:** Partial unique constraint (`one_accepted_offer_per_order`), unique `(order, rider)`, `CHECK` constraints on `active_orders_count` and `reserved_orders_count`, canonical lock order (`Order → Rider → DispatchOffer`), `SKIP LOCKED` job leases with fencing tokens.
- **Why:** Application-level checks alone cannot prevent race conditions under concurrent requests or multiple workers.
- **Advantages:** Hard correctness guarantees enforced by PostgreSQL itself (verified with `0` double assignments and `0` capacity violations even during saturated failure testing).
- **Disadvantages / Trade-offs:** Requires careful lock ordering and `select_for_update(of=("self",))` on nullable joins.
- **Reconsider:** Never remove these invariants; any optimization must preserve them.
