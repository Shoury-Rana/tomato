# Tomato Live — Testing and Verification Baseline

Establishes the current verified state of Tomato Live as the baseline for future changes and optimizations.

---

## 1. Automated Test Suite (`24 tests`)

Run locally against PostgreSQL + Redis (override env vars if `.env` points to a remote DB/Redis):

```powershell
$env:DATABASE_URL="postgresql://postgres:admin@localhost:5432/tomato_db"
$env:REDIS_URL="redis://localhost:6379"
uv run python manage.py test -v 2
uv run python manage.py spectacular --validate --file NUL
```

Baseline before the 4 new audit tests: **`20/20` passed**; OpenAPI validation **`0` errors, `0` warnings**. Re-run after applying the `tests_audit.py` update to confirm **`24/24`**.

*(Operational note: Running `test_concurrent_dispatch_workers_respect_pending_reservations` against remote Neon Free can spin on remote TLS round-trips exceeding the retry backoff window. Always run Django tests against local PostgreSQL/Redis.)*

### Test Categories & Files

| File | Tests | Coverage |
| :--- | :--- | :--- |
| [apps/dispatch/tests.py](../apps/dispatch/tests.py) | `8` | Eval flag off (`403`), idempotent order creation + mismatch (`409`), webhook HMAC/stale/mismatch/idempotency + unpaid accept (`409`), full dispatch → expiry → reassignment → delivery → capacity release, Redis heartbeat offline detection, illegal state transition (`409`), deterministic AI support response, SSE rejects query-string token (`401`) |
| [apps/dispatch/tests_audit.py](../apps/dispatch/tests_audit.py) | `13` | Wrong-rider location spoofing (`403`), mismatched order total (`400`), unauthorized SSE customer (`403`) + reconnect snapshot, cancellation releasing reserved & active capacity, offer reject & late expired accept releasing reservation, stale `RUNNING` job recovery respecting active leases, all 11 `classify_delay_reason` branches, mocked 2-turn LLM tool-calling (`tool_choice="required"`) + API failure fallback, omitted total + numeric price + HTTP `READY → CANCELLED` reservation release, webhook missing/malformed/future signature + `CANCELLED` non-resurrection, `MAX_DISPATCH_ATTEMPTS = 10` retry cap, `GET /api/orders/:id` role checks + JSON `404` when `DEBUG=false`, concurrent multi-worker pending-reservation safety (`TransactionTestCase`) |
| [apps/dispatch/tests_concurrency.py](../apps/dispatch/tests_concurrency.py) | `3` | Multi-threaded PostgreSQL tests (`TransactionTestCase`): 5 concurrent accepts on 1 order (strictly 1 winner), 6 concurrent accepts on 1 `capacity=2` rider (strictly 2 accepted), 5 concurrent duplicate payment webhooks (exactly 1 `PaymentEvent`) |

### Known Testing Gaps
- Tests live in `apps/dispatch/` rather than per-app `tests.py` files (all apps are exercised end-to-end).
- No automated test simulates an actual OS-level `SIGKILL` crash mid-job (lease recovery is tested by seeding an expired `locked_at` row).
- No Django unit test opens a real HTTP SSE socket (live SSE streaming is covered by `scripts/test_suite.py`).

---

## 2. Local Benchmarks (`dff5e24`, `ASGI_SYNC_EXECUTOR_WORKERS=12`)

**Hygiene note:** `scripts/test_suite.py` does not delete seeded rows or flush Redis. Truncate Postgres tables and run `FLUSHDB` on Redis before repeating load tests; otherwise leftover `READY` orders inside the retry window can be picked up by the next run's riders (`external_delivered`), and unsearched stale IDs remain in `riders:geo`.

### High Preset (`150r / 15rest / 50c / 500 orders`, `deadline=240s`, `sse=10`)
- Best clean local run (`local-example / high`, `2026-12-26T16:26:33Z`, local PG + Redis, `12` workers):
  - **`52/52` checks passed**, `20/20` Django tests OK, OpenAPI valid.
  - **`500/500` delivered in `229.28s`** (`2.18 orders/s`, `49.15 req/s`), `0` errors / `0` timeouts / `0` double assignments / `0` capacity violations, `10/10` SSE streams ok.
  - Single-shot `POST /api/eval/actors`: `100.9ms`.
  - Under `105 req/s` background rider load (`150` riders pinging every `5s` + polling every `2s`), subsequent local runs hovered at `31–44 req/s` (`462–484/500` inside `240s`) due to single-process GIL/contention variance triggering 30s offer-expiry cascades — while **always** preserving `0` double assignments, `0` capacity violations, and exact `active + reserved + delivered = 500` conservation. *(Free-threaded `py3.15t` and `Workers=16` did not improve throughput over standard `3.15` at `Workers=12`.)*

### Earlier Local 100-Rider / 300-Order (`moderate`) Before vs. After `ThreadedASGIHandler`

| Metric | Before Fix (Default Django ASGI) | After Fix (`ThreadedASGIHandler`, `20w`) |
| :--- | :--- | :--- |
| Orders submitted | `237 / 300` | **`300 / 300`** |
| Assignment completion time | `188.28s` (timed out) | **`44.82s`** (`6.69 orders/s`) |
| HTTP timeouts/errors | `296` | **`0`** |
| Double assignments / capacity violations | `0 / 0` | **`0 / 0`** |
| `/health` with 2 SSE connections | `80.1 ms` | **`12.4 ms`** |

---

## 3. Live Deployment Verification (`https://tomato-0i3x.onrender.com/`)

- **Render Free (`0.1 vCPU`) + Neon + Upstash (all Singapore), `dff5e24`, `deployed / moderate` (`100r / 300o / 120s`):**
  - **`49/52` checks passed** (all functional, SSE, AI support, and single-shot `eval/actors` `307ms` checks green; live Groq tool-calling `1.2–1.3s`; `0` HTTP errors, `0` double assignments, `0` capacity violations).
  - Throughput capped at **`12.09 req/s`** (`116/300` delivered within `120s`; idle PBKDF2 invalid-login took `3.07s` vs `0.91s` locally), confirming Render Free's `0.1 vCPU` ceiling.
  - Dispatch retry cap (`MAX_DISPATCH_ATTEMPTS`) was verified live in Neon (all 295 leftover `READY` orders stopped cleanly at the cap; code cap subsequently tightened from `15` → **`10`**).

---

## 4. Load Simulator (`scripts/simulate.py`)

```powershell
uv run python scripts/simulate.py --url http://127.0.0.1:8000 --riders 100 --orders 200
```
Supports `--url`, `--riders`, `--orders`, and `--webhook-secret` (default `whsec_aiopen_r2_test`). Asserts zero double assignments and zero rider capacity violations client-side while pinging moving riders every `5s`.