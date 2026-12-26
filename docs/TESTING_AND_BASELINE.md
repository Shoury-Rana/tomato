# Tomato Live — Testing and Verification Baseline

Establishes the current verified state of Tomato Live as the baseline for future changes and optimizations.

---

## 1. Automated Test Suite (`20 tests`)

Run locally against PostgreSQL + Redis (override env vars if `.env` points to Neon/Upstash):

```powershell
$env:DATABASE_URL="postgresql://postgres:admin@localhost:5432/tomato_db"
$env:REDIS_URL="redis://localhost:6379"
uv run python manage.py test -v 2
uv run python manage.py spectacular --validate --file NUL
```

Latest local result: **`20/20` passed in `3.616s`**; OpenAPI validation **`0` errors, `0` warnings**.

*(Operational note: Running `test_concurrent_dispatch_workers_respect_pending_reservations` against remote Neon Free can spin indefinitely because remote TLS round-trips exceed the `5s` dispatch retry backoff, keeping retry jobs immediately due inside `while process_one_job():`. Run tests against local PostgreSQL/Redis.)*

### Test Categories & Files

| File | Tests | Coverage |
| :--- | :--- | :--- |
| [apps/dispatch/tests.py](../apps/dispatch/tests.py) | `8` | Eval flag off (`403`), idempotent order creation + mismatch (`409`), webhook HMAC/stale/mismatch/idempotency + unpaid accept (`409`), full dispatch → expiry → reassignment → delivery → capacity release, Redis heartbeat offline detection, illegal state transition (`409`), deterministic AI support response, SSE rejects query-string token (`401`) |
| [apps/dispatch/tests_audit.py](../apps/dispatch/tests_audit.py) | `9` | Wrong-rider location spoofing (`403`), mismatched order total (`400`), unauthorized SSE customer (`403`) + reconnect snapshot, cancellation releasing both reserved & active capacity, offer reject & late expired accept releasing reservation, stale `RUNNING` job recovery respecting active leases, all 11 `classify_delay_reason` branches, mocked 2-turn LLM tool-calling (`tool_choice="required"`) + API failure fallback, concurrent multi-worker pending-reservation safety (`TransactionTestCase`) |
| [apps/dispatch/tests_concurrency.py](../apps/dispatch/tests_concurrency.py) | `3` | Multi-threaded PostgreSQL tests (`TransactionTestCase`): 5 concurrent accepts on 1 order (strictly 1 winner), 6 concurrent accepts on 1 `capacity=2` rider (strictly 2 accepted), 5 concurrent duplicate payment webhooks (exactly 1 `PaymentEvent`) |

### Known Testing Gaps
- Tests are concentrated in `apps/dispatch/` rather than split into per-app `tests.py` files (all apps are exercised end-to-end).
- No automated test simulates an actual OS-level `SIGKILL` crash mid-job (lease recovery is tested by seeding an expired `locked_at` row).
- No automated pytest/unit test opens a real HTTP SSE socket (live SSE streaming was verified separately against Uvicorn locally and against Render).
- [scripts/simulate.py](../scripts/simulate.py) exists for `G2` (`--riders 100 --orders 200`); the 100r/300o benchmark below used a scratch harness that additionally measured per-endpoint latencies, SSE, and DB invariants.

---

## 2. Local 100-Rider / 300-Order Benchmark

**Environment:** Local Windows machine, Uvicorn (`--workers 1`), `ThreadedASGIHandler` with `ASGI_SYNC_EXECUTOR_WORKERS=20`, local PostgreSQL 17.5, local Redis. Clean truncated DB and flushed Redis before run. `100` riders (`capacity=2`, polling every `2s`), `10` restaurants, `30` customers, `300` orders submitted in waves of `25` concurrent tasks.

> **Important:** These are **local development benchmark results**, NOT Render Free production benchmark guarantees.

### Before vs. After `ThreadedASGIHandler` + Reservations + Leases

| Metric | Local Before Fix (Default Django ASGI) | Local After Fix (`ThreadedASGIHandler`) | Live Render Result |
| :--- | :--- | :--- | :--- |
| Orders submitted | `237 / 300` | **`300 / 300`** | Not run at 300-order scale (5-order smoke test only) |
| Submission time | `188.28s` | **`40.77s`** | — |
| Orders assigned and delivered | `30 / 237` | **`300 / 300`** (`+1` SSE audit order = `301` in DB) | `4 / 5` in 30s smoke window (`1/1` in E2E SSE test) |
| Assignment completion time | `188.28s` (timed out) | **`44.82s`** | — |
| Assignment throughput | `0.16 orders/s` | **`6.69 orders/s`** | — |
| HTTP timeouts/errors | `296` (`233` rider, `63` order `ReadTimeout`) | **`0`** (`{}`) | **`0`** |
| Double assignments | `0` (client & DB) | **`0`** (client & DB) | **`0`** |
| Capacity violations | `0` (client & DB) | **`0`** (client & DB) | **`0`** (unverified via direct DB query post-smoke) |
| Stranded jobs | `1` `RUNNING`, `206` `PENDING` | **`0`** (`DONE=301` each job type) | Not directly queried on Neon post-run |
| Expired offers | `214` | **`0`** (`ACCEPTED=301`) | — |
| `/health` with 2 SSE connections | `80.1 ms` | **`12.4 ms`** | `1047 ms` (1 SSE stream, remote Render+Neon+Upstash) |

### Local Post-Fix Latency Percentiles (`ms`, `p50 / p95 / max`)
- `POST /api/orders` (`create`): `745.7 / 3515.6 / 6148.8`
- `POST /api/payments/webhook` (`pay`): `733.8 / 3557.7 / 7133.0`
- `POST /api/orders/:id/status` (`READY`): `686.7 / 2994.0 / 5812.4`
- `POST /api/riders/:id/location` (`ping`): `685.5 / 3009.6 / 7160.5`
- `POST /api/riders/:id/offers/:id/accept` (`accept`): `670.1 / 2492.0 / 8412.3`
- Assignment latency (`ready_at → accepted`): `6264.6 / 11605.2 / 17359.0` (dominated by the simulator's `2s` rider poll loop + `25`-wide submission waves)
- Post-run Redis: `101` keys (`100` heartbeats + `riders:geo`), `1.77M` memory.
- Post-run Rider sums in Postgres: `active_orders_count = 0`, `reserved_orders_count = 0`.

---

## 3. Live Deployment Verification (`https://tomato-0i3x.onrender.com/`)

Verified via a one-off async `httpx` script against the deployed Render Free + Neon Free + Upstash Free service.

**Summary: `30 / 31` checks passed** (`0` HTTP errors, `0` 5xxs, `0` double assignments).

- **Verified passing (`30/30` functional & security checks):**
  - `GET /health` (`200`, `database: ok, redis: ok`, `3208ms` initial; `1047ms` while SSE open), `GET /docs` (`200`), `GET /api/schema` (`200`).
  - `POST /api/eval/actors` (`201`, UUID format verified, `3972ms`).
  - Auth/RBAC/validation: unauth `401`, wrong-rider location `403`, missing `Idempotency-Key` `400`, mismatched order total `400`.
  - Orders & state machine: `201` create, `200` idempotent replay, `409` payload mismatch, `409` illegal `PLACED → DELIVERED`, `409 PAYMENT_REQUIRED` unpaid accept.
  - Payment webhooks: forged HMAC `401`, stale timestamp `401`, amount mismatch `400`, valid webhook `200 processed` (`PLACED → ACCEPTED`), duplicate `event_id` `200 already_processed`.
  - SSE live tracking: query-string token `401`, wrong customer `403`, non-blocking `/health`, exact 9 events received (`snapshot`, `order.status`, `order.status`, `rider.location`, `eta.updated`, `order.status`, `rider.location`, `eta.updated`, `order.status`).
  - Async dispatch: `READY` returned `assigned_rider_id=None`; lifespan worker created offer for nearest rider `r1` in `3611ms`; `accept → PICKED_UP → DELIVERED` all `200`.
  - AI support: wrong customer `403`; owner customer `200` with **`mode=llm_tool_calling`**, `reason=DELIVERED` (`3145ms`).
- **Concurrent smoke test (`5 riders, 5 orders`, `30s` polling cap):**
  - **`FAIL` on `5/5` timing assertion:** `4 / 5` delivered within `30s`, `0` double assignments, `0` errors (`errs=[]`).
  - Observed `p50` latencies: `create=3213.2ms`, `pay=2254.5ms`, `ready=1893.7ms`.
  - Cause: Sequential rider polling (`5` riders × `~1s` RTT each) inside a `30s` window combined with Render Free CPU + remote Neon/Upstash TLS latency.

---

## 4. Load Simulator (`scripts/simulate.py`)

```powershell
uv run python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
```
Supports `--url`, `--riders`, `--orders`, and `--webhook-secret` (default `whsec_aiopen_r2_test`). Asserts zero double assignments and zero rider capacity violations client-side while pinging moving riders every `5s`.
