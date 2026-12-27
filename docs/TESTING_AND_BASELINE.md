# Tomato Live — Testing and Verification Baseline

Tracks the automated Django test suite, local benchmarks, live Azure verification, and historical Render Free baseline.

---

## 1. Automated Test Suite (`24 tests`)

Run locally against PostgreSQL + Redis:

```powershell
$env:DATABASE_URL="postgresql://postgres:admin@localhost:5432/tomato_db"
$env:REDIS_URL="redis://localhost:6379"
uv run python manage.py test -v 2
uv run python manage.py spectacular --validate --file NUL
```

| File | Tests | Coverage |
| :--- | :--- | :--- |
| [apps/dispatch/tests.py](../apps/dispatch/tests.py) | `8` | Eval flag off (`403`), idempotent order creation + mismatch (`409`), webhook HMAC/stale/mismatch/idempotency + unpaid accept (`409`), full dispatch → expiry → reassignment → delivery → capacity release, Redis heartbeat offline detection, illegal state transition (`409`), deterministic AI support response, SSE rejects query-string token (`401`) |
| [apps/dispatch/tests_audit.py](../apps/dispatch/tests_audit.py) | `13` | Wrong-rider location spoofing (`403`), mismatched order total (`400`), unauthorized SSE customer (`403`) + reconnect snapshot, cancellation releasing reserved & active capacity, offer reject & late expired accept releasing reservation, stale `RUNNING` job recovery respecting active leases, all 11 `classify_delay_reason` branches, mocked 2-turn LLM tool-calling (`tool_choice="required"`) + API failure fallback, omitted total + numeric price + HTTP `READY → CANCELLED` reservation release, webhook missing/malformed/future signature + `CANCELLED` non-resurrection, `MAX_DISPATCH_ATTEMPTS = 10` retry cap, `GET /api/orders/:id` role checks + JSON `404` when `DEBUG=false`, concurrent multi-worker pending-reservation safety (`TransactionTestCase`) |
| [apps/dispatch/tests_concurrency.py](../apps/dispatch/tests_concurrency.py) | `3` | Multi-threaded PostgreSQL tests (`TransactionTestCase`): 5 concurrent accepts on 1 order (strictly 1 winner), 6 concurrent accepts on 1 `capacity=2` rider (strictly 2 accepted), 5 concurrent duplicate payment webhooks (exactly 1 `PaymentEvent`) |

### Known Testing Gaps
- Tests live in `apps/dispatch/` rather than per-app `tests.py` files (all apps are exercised end-to-end).
- No automated test simulates an OS-level `SIGKILL` crash mid-job (lease recovery is tested via an expired `locked_at` row).
- No Django unit test opens a real HTTP SSE socket (covered end-to-end by `scripts/test_suite.py`).

---

## 2. Live Azure Deployment (`https://tomato.shouryrana.com`)

Deployed on `Standard_B2ats_v2` (2 vCPU AMD, 1 GiB RAM + 2 GiB swap, `Malaysia West`) with Docker Compose (`postgres:17-alpine`, `redis:8-alpine`, `web: python:3.15-slim`, `caddy:2-alpine`).

Verification command:

```powershell
uv run python scripts/test_suite.py --mode deployed --level moderate --url https://tomato.shouryrana.com --include-expiry --include-offline --include-keepalive
```

- **Status:** Deployment healthy (`/health` `200`, valid Let's Encrypt HTTPS cert, migrations applied, dispatch worker active, live `test_suite.py` reports passing).
- *(Paste exact summary metrics — checks passed, `orders_delivered`, `orders_per_sec`, `p50/p95` latencies, `llm_tool_calling` mode — from your `test_results/.../report.md` here when archiving your final snapshot.)*
- **Post-test hygiene:** Run `./scripts/reset_state.sh --yes` on the VM before handing off the URL so zero leftover `READY` orders or stale `riders:geo` members remain.

---

## 3. Historical Local Benchmarks (`dff5e24`, `ASGI_SYNC_EXECUTOR_WORKERS=12`)

- **High Preset (`150r / 15rest / 50c / 500 orders`, `deadline=240s`, `sse=10`, local PG + Redis):**
  - Best clean run: **`52/52` checks passed**, **`500/500` delivered in `229.28s`** (`2.18 orders/s`, `49.15 req/s`), `0` errors / timeouts / double assignments / capacity violations, `10/10` SSE streams ok.
  - Subsequent local runs hovered at `31–44 req/s` (`462–484/500` within `240s`), always preserving `0` double assignments and `0` capacity violations.
- **Moderate Preset (`100r / 300o`) Before vs. After `ThreadedASGIHandler` (`20w`):**
  - Before: `237/300` submitted, `188.28s` timed out, `296` HTTP errors, `/health` during 2 SSE = `80.1 ms`.
  - After: **`300/300` delivered in `44.82s`** (`6.69 orders/s`), **`0` errors**, `/health` during 2 SSE = **`12.4 ms`**.

---

## 4. Historical Retired Deployment (Render Free + Neon + Upstash, `tomato-0i3x.onrender.com`)

- `deployed / moderate` (`100r / 300o / 120s`, `dff5e24`, Singapore): `49/52` checks passed, `0` errors / double assignments / capacity violations, live Groq tool-calling `1.2–1.3s`, but throughput capped at **`12.09 req/s`** (`116/300` delivered in `120s`) due to Render Free's `0.1 vCPU` ceiling. Retired in favor of the Azure VM deployment above.

---

## 5. Load Simulator (`scripts/simulate.py`)

```powershell
uv run python scripts/simulate.py --url https://tomato.shouryrana.com --riders 100 --orders 200
```
Supports `--url`, `--riders`, `--orders`, and `--webhook-secret` (default `whsec_aiopen_r2_test`).