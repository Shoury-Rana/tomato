# Tomato Live — Future Optimization Baseline

Records the current implementation as the measured baseline before any future optimization work. **No optimizations are implemented here.**

---

## 1. Current Resource Boundaries & Constraints

| Component | Current Configuration | Free-Tier / Architectural Constraint |
| :--- | :--- | :--- |
| **Render Free Web Service** | `1` Uvicorn worker, `ASGI_SYNC_EXECUTOR_WORKERS=4` | Constrained CPU/RAM, cold starts on idle, single process only |
| **Neon Free PostgreSQL** | `CONN_MAX_AGE=60`, `CONN_HEALTH_CHECKS=True`, pooled runtime URL | Autosuspend/cold start, connection limit, remote TLS RTT |
| **Upstash Free Redis** | `GEOADD`/`SET EX 60` on pings, `GEOSEARCH`/`MGET` on dispatch | Monthly command quota, remote TLS RTT |
| **Dispatch Worker** | `1` daemon thread, `0.5s` poll, `60s` lease, `15s` reaper | Sequential job processing; periodic DB polling even when idle |
| **Event Hub** | In-memory `asyncio.Queue` (`maxsize=100`) | Single-process only |

---

## 2. Observed Bottlenecks (Measured) vs. Hypothetical Concerns

### Actually Observed Bottlenecks
1. **Remote network RTT on Render Free + Neon + Upstash (Live):**
   - `/health` took `3208ms` initially and `1047ms` warm (vs. `12.4ms` locally).
   - `create` / `pay` / `ready` `p50` latencies were `3213ms` / `2255ms` / `1894ms` live (vs. `746ms` / `734ms` / `687ms` locally under 100r/300o burst).
   - Likely amplified by cross-region latency (Render vs. Neon vs. Upstash region mismatch) and cold/low CPU.
2. **Threadpool contention under burst (Local 100r/300o):**
   - With `20` executor threads, `100` riders polling every `2s` + `25`-wide order waves still pushed `p50` latency to `670–746ms` and `p95` to `2.5–3.6s` (even though all `300/300` completed in `44.82s` with `0` errors).
   - On Render Free where `ASGI_SYNC_EXECUTOR_WORKERS` defaults to `4`, heavy concurrent bursts will queue faster.
3. **Per-ping PostgreSQL queries (Code-verified):**
   - Every `POST /api/riders/:id/location` executes:
     1. JWT user lookup (`User.objects.get`)
     2. `Rider.objects.filter(id=rider_id).first()`
     3. Active `Order.objects.select_related("restaurant").filter(assigned_rider_id=..., status__in=...)`
   - At `100` riders pinging every `5s` (`20 req/s`), that is `~60 QPS` to PostgreSQL purely for location pings.
4. **Idle DB polling by dispatch worker (Code-verified):**
   - When idle, the worker queries `dispatch_jobs` every `0.5s` (`2 QPS`) and runs `recover_stale_jobs` every `15s`. On Neon Free, continuous polling can prevent autosuspend.
5. **Sequential offer polling in smoke tests:**
   - Polling riders sequentially over remote HTTPS multiplied wall-clock delay in the live 5-order smoke test (`4/5` in `30s`).

### Hypothetical Future Scaling Concerns (Not Yet Observed)
- Single dispatch worker thread falling behind at `>50–100` concurrent `READY` events/second.
- Redis memory / `GEOSEARCH` cost at tens of thousands of concurrent riders.
- In-memory `OrderEventHub` fan-out across thousands of concurrent SSE subscribers on one event loop.
- UUID index fragmentation at multi-million row scale.

---

## 3. Baseline Metrics to Compare Against

- **Local 100r / 300o (20 executor threads, local PG 17.5 + Redis):**
  - `300/300` submitted in `40.77s`, delivered in `44.82s` (`6.69 orders/s`), `0` errors/timeouts, `0` double assignments, `0` capacity violations, `0` expired offers, `0` stranded jobs.
  - `/health` with 2 open SSE streams: `12.4ms`.
  - Assignment latency (`ready_at → accepted`): `p50 6.26s`, `p95 11.61s`, `max 17.36s`.
- **Live Render Free (`5` orders smoke test + full E2E):**
  - `30/31` checks passed, `0` errors, `0` double assignments.
  - `POST /api/support/ask` live Groq tool-calling: `3145ms`.
  - `READY` → worker offer creation: `3611ms`.

---

## 4. Potential Optimization Directions (Ranked by Impact / Complexity)

| Rank | Optimization | Expected Impact | Complexity | Trade-Off |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Co-locate Render, Neon, and Upstash in the same region** | High (live latency) | Trivial (config) | None |
| **2** | **Tune `ASGI_SYNC_EXECUTOR_WORKERS` (e.g., `8–12`)** | High (burst concurrency) | Trivial (env var) | Higher peak DB connections against Neon Free |
| **3** | **Avoid redundant DB queries on `POST /api/riders/:id/location`** (verify rider ID from JWT claim + short-TTL cache of active assigned orders) | High (cuts ~60 QPS on pings) | Low–Medium | Slight staleness window on order assignment unless invalidated |
| **4** | **Batch/parallel dispatch worker or `N=2` worker threads** | Medium–High (burst dispatch) | Low | Slightly higher DB connection count |
| **5** | **Exponential idle backoff in dispatch worker** (or `LISTEN/NOTIFY`) | Medium (saves Neon idle compute) | Low–Medium | Slightly slower pickup when woken by external worker |
| **6** | **Redis Pub/Sub backend for `OrderEventHub`** | Required for multi-worker/horizontal scale | Medium | Consumes Upstash Free command quota |
| **7** | **Convert hot read endpoints (`GET /offers`, `POST /location`) to native async** | Medium | Medium–High | More code complexity; requires async ORM/Redis clients |

---

## 5. What to Measure Before Optimizing

1. Confirm actual **region** of Render, Neon, and Upstash before changing code.
2. Measure per-query latency breakdown (DB connect vs. JWT lookup vs. view query vs. Redis RTT) on Render.
3. Measure actual queue depth (`dispatch_jobs WHERE status='PENDING'`) and `locked_at` processing duration during a burst.
4. Measure Upstash monthly command usage and Neon active compute hours.

---

## 6. Correctness Invariants That Must Never Regress

Any future optimization **must** preserve:
1. `dispatch_offers.one_accepted_offer_per_order` (zero double assignment).
2. `dispatch_offers.one_offer_per_order_rider` (no repeat offers to same rider).
3. `riders.rider_active_plus_reserved_lte_capacity` and `>= 0` constraints (zero capacity overflow).
4. Canonical lock order: `Order → Rider (sorted ID) → DispatchOffer`.
5. Deferred exception pattern in `accept_offer` so expired/cancelled offer cleanup commits before returning `409`.
6. Lease + `locked_by` fencing token on `DispatchJob`.
7. HMAC-SHA256 verification + replay tolerance + `PaymentEvent.event_id` uniqueness.
8. Idempotent `POST /api/orders` via `(customer, idempotency_key)` + SHA-256 `request_hash`.
9. Strict Bearer-only auth on `GET /api/orders/:id/track`.
10. Tool-grounded `POST /api/support/ask` (`tool_choice="required"` on turn 1, authoritative DB `status` and `delay_reason`).
