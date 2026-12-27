## 1. All Flags Explained (`scripts/test_suite.py`)

### Target, Mode & Environment
| Flag | Type / Default | What It Does |
| :--- | :--- | :--- |
| `--mode` | **Required** (`local-env` \| `local-example` \| `deployed`) | Selects target config. `local-env` reads `.env`, `local-example` reads `.env.example`, `deployed` skips reading local `.env` files unless `--env-file` is passed. |
| `--level` | `low` (`low` \| `moderate` \| `high` \| `custom`) | Picks a preset load profile:<br>• `low`: `10r / 2rest / 5c / 20 orders`, conc `5`, `2` SSE, `60s` deadline<br>• `moderate`: `100r / 10rest / 30c / 300 orders`, conc `25`, `5` SSE, `120s` deadline *(matches eval checklist)*<br>• `high`: `150r / 15rest / 50c / 500 orders`, conc `30`, `10` SSE, `240s` deadline<br>• `custom`: starts from `50r / 5rest / 15c / 100 orders` and applies your override flags |
| `--url` | `None` | Overrides base URL. Defaults to `https://tomato-0i3x.onrender.com` for `deployed`, or `http://127.0.0.1:<port>` for local modes. |
| `--env-file` | `None` | Points to a custom env file instead of `.env` or `.env.example`. |
| `--webhook-secret` | `None` | Overrides the HMAC signing secret used for `X-Signature`. Defaults to `PAYMENT_WEBHOOK_SECRET` from env file in local modes, else `whsec_aiopen_r2_test`. |

### Local Server & Django Checks
| Flag | Type / Default | What It Does |
| :--- | :--- | :--- |
| `--start-server` | Boolean flag | For local modes only: launches `python -m uvicorn config.asgi:application --host 127.0.0.1 --port <port> --workers 1` with the selected env file explicitly injected (so `.env.example` isn't shadowed by `.env` inside `config/settings.py`), waits for `/health`, writes logs to `server.log`, and terminates it on exit. |
| `--port` | `8000` | Port used for `--start-server` and default local URL. |
| `--no-override-eval` | Boolean flag | By default, `--start-server` forces `ENABLE_EVAL_ENDPOINTS=true` in the subprocess (since `.env.example` sets `false`). Pass this flag to leave it untouched (most suites will fail with `403 EVAL_DISABLED`). |
| `--run-django-tests` | Boolean flag | Runs `manage.py test -v 1` and `manage.py spectacular --validate` with the selected env *(ignored in `deployed` mode)*. **Avoid with remote Neon** because the concurrent-reservation test can spin on remote TLS latency. |

### Read-Only DB & Redis Audit
| Flag | Type / Default | What It Does |
| :--- | :--- | :--- |
| `--check-db` | Boolean flag | Runs **strictly read-only** post-run invariant checks via `psycopg` and `redis`: global double-accepted orders, capacity-constraint violations, `dispatch_jobs`/`dispatch_offers` counts, active/reserved sums for the load riders, payment events count, and Redis `dbsize` / `ZCARD riders:geo` / memory. |
| `--db-url` | `None` | Overrides Postgres DSN for `--check-db` (required if you ever want `--check-db` in `deployed` mode; otherwise local modes read `DATABASE_URL` from the env file). |
| `--redis-url` | `None` | Overrides Redis DSN for `--check-db` (same behavior as `--db-url`). |

### Suite Selection & Wall-Clock TTL Checks
| Flag | Type / Default | What It Does |
| :--- | :--- | :--- |
| `--skip-functional` | Boolean flag | Skips Suite 2 (auth, validation, orders, webhooks, basic dispatch, AI support). |
| `--skip-sse` | Boolean flag | Skips Suite 3 (2 concurrent SSE streams, reconnect snapshot, non-blocking `/health`). |
| `--skip-load` | Boolean flag | Skips Suite 4 (load & concurrency benchmark). |
| `--include-expiry` | Boolean flag | Runs a real wall-clock **30s offer TTL expiry + reassignment** test in an isolated coordinate zone (runs concurrently with the load suite to save time). |
| `--include-offline` | Boolean flag | Runs a real wall-clock **65s silent-rider offline detection** test (`13 × 5s`) in an isolated coordinate zone (runs concurrently with load). |
| `--include-keepalive` | Boolean flag | Opens an idle SSE stream inside Suite 3 for up to `22s` and verifies at least one `: keepalive` comment arrives (`SSE_KEEPALIVE_SECONDS=15`). |

### Resilience, Extra Load & Output
| Flag | Type / Default | What It Does |
| :--- | :--- | :--- |
| `--seed-fallback-chunk` | `0` (disabled) | Always tries **single-shot** `POST /api/eval/actors` first (recording whether it passed/failed). If it fails/times out and this is `> 0` (e.g., `20`), retries seeding in chunks of `N` so the load benchmark can still run and gather data. |
| `--enable-llm-load` | `0` (disabled) | Sends `N` sequential `POST /api/support/ask` calls starting 5s into the load phase (helps check if slow Groq calls impact latency/executor threads). *(Note: it runs sequentially in 1 coroutine, not `N` parallel LLM calls.)* |
| `--save-raw` | Boolean flag | Also writes per-request rows (`ts`, `phase`, `method`, `endpoint`, `status`, `latency_ms`, `ok`) to `raw_requests.jsonl`. Leave off to save disk/clutter. |
| `--out-dir` | `<project>/test_results` | Base directory where `<timestamp>_<mode>_<level>/` folders are created. |

### Custom Load Overrides & HTTP Timeout
*(Each overrides the selected `--level` preset when provided.)*
| Flag | Preset Value (`low` / `moderate` / `high`) | Meaning |
| :--- | :--- | :--- |
| `--riders` | `10` / `100` / `150` | Number of riders seeded for load (each runs a ping loop + poll/deliver loop). |
| `--restaurants` | `2` / `10` / `15` | Number of restaurants seeded. |
| `--customers` | `5` / `30` / `50` | Number of customers seeded. |
| `--orders` | `20` / `300` / `500` | Total orders created, paid, marked `READY`. |
| `--rider-capacity` | `2` / `2` / `2` | `rider_capacity` passed to `POST /api/eval/actors`. |
| `--concurrency` | `5` / `25` / `30` | `asyncio.Semaphore` limit for parallel order submission (`create → pay → READY`). |
| `--ping-interval` | `5.0`s | Delay between each rider's `POST /api/riders/:id/location` pings. |
| `--poll-interval` | `2.0`s | Delay between each rider's `GET /offers` polls (and delivery step tick). |
| `--sse-streams` | `2` / `5` / `10` | Number of load orders monitored simultaneously with live SSE clients. |
| `--deadline` | `60` / `120` / `240` s | Max wall-clock wait for all submitted orders to reach `DELIVERED`. *(Wait loop begins after `submit_task` finishes.)* |
| `--http-timeout` | `30.0`s | Default per-request read timeout (`httpx`) for general requests *(individual load/support/seed calls already set `30s`/`120s` explicitly)*. |

### `scripts/compare_reports.py` Flags
- `before` (positional) — path to baseline `report.json`
- `after` (positional) — path to comparison `report.json`
- `--out` (optional) — also save the comparison Markdown table to a file

---

## 2. Does It Simulate the Problem Statement's Automated Hook & Evaluator Accurately?

### What Matches Closely
- **Hook 1 (`POST /api/eval/actors`):** Sends the exact body (`riders`, `restaurants`, `customers`, `near: {lat, lng}`, `rider_capacity`), checks `201`, UUIDs, `token`, `capacity`, and attempts a **single-shot** call first before any fallback chunking.
- **Hook 2 (`GET /api/riders/:id/offers`):** Asserts the exact item keys `{"offer_id", "order_id"}`.
- **Hook 3 (`POST /api/payments/webhook`):** Signs the **raw JSON body bytes** with `X-Signature: t=<unix>,v1=<HMAC-SHA256(secret, "<t>.<raw_body>")>` using `whsec_aiopen_r2_test` and the exact payload `{"id", "type": "payment.succeeded", "data": {"order_id", "amount"}}`.
- **Hook 4 (Order JSON):** Asserts `id`, `status`, and `total` are returned.
- **Exact eval traffic shape:** `--level moderate` runs **`100` riders, `300` orders, `120s` deadline**, `5.0s` rider location pings, async `READY` check (`assigned_rider_id=None`), concurrent per-rider polling, zero double-assignment assertion, and zero capacity-violation assertion.
- **Real TTL behavior:** `--include-expiry` waits a real `32s` for offer expiration + reassignment; `--include-offline` waits a real `65s` with zero pings to prove offline detection.

### Key Differences vs. What an Evaluator Might Do
1. **Delivery hold time:** In load mode, after accepting an order, our rider waits one `--poll-interval` (`2s`) and immediately marks `PICKED_UP → DELIVERED`. An evaluator might deliver immediately (higher churn) **or** keep orders in flight longer (heavier `capacity=2` saturation).
2. **Input format variations:** Our script sends `"price"` and `"total"` as strings (`"200.00"`). Numeric `price` and omitted `total` are now verified in Django `tests_audit.py`.
3. **Seeding style:** Our script tests one big `POST /api/eval/actors` call first. An evaluator might call it once with `100` riders, or multiple times with smaller batches, or with different `rider_capacity` (e.g., `1` or `3`).
4. **Cross-rider accept race under load:** In functional tests, we race the **same** rider accepting the **same** offer twice (`[200, 409]`). We rely on Django's `tests_concurrency.py` (`--run-django-tests`) for true multi-rider races on one order and `capacity=2` overflow races (because normal dispatch never sends two simultaneous pending offers for one order over HTTP).
5. **AI prose check:** Suite 2 checks top-level `status`, `delay_reason.reason_code`, and `len(tool_calls) >= 1`, but does **not** parse the LLM's natural-language `answer` text to confirm it never contradicts `status`.
6. **ETA directionality:** Suite 3 checks all 4 SSE event types arrive, `eta_seconds >= 60`, and stream terminates on `DELIVERED`, but doesn't strictly assert `eta_seconds` decreases monotonically or that `rider.location` lat/lng exactly match the pinged coordinates.
7. **`--enable-llm-load N` concurrency:** Runs those `N` support requests sequentially rather than in parallel, so it does not fully stress threadpool exhaustion from `N` simultaneous slow Groq calls.
8. **No post-run cleanup:** `test_suite.py` leaves seeded rows and `riders:geo` members in Postgres/Redis. Truncate DB tables and run `FLUSHDB` between local load runs to prevent leftover `READY` orders (`external_delivered`) from affecting the next run.

---

## 3. Complete Endpoint Coverage Matrix (All 16 Routes in `config/urls.py`)

| # | Route | Tested by `test_suite.py`? | What Is Tested | What Is **Left Out** *(or covered by Django tests)* |
| :- | :--- | :--- | :--- | :--- |
| 1 | `GET /admin/` | **No** | — | Out of scope (Django admin UI). |
| 2 | `GET /health` | **Yes** | Initial, warm, and non-blocking during 2 open SSE streams. | Degraded `503` state (DB/Redis down). |
| 3 | `GET /api/schema` | **Yes** | `200`, contains `/api/orders`, notes whether `track` is in schema. | Schema semantics *(covered by `--run-django-tests` → `spectacular --validate`)*. |
| 4 | `GET /docs` | **Yes** | `200`, contains `"swagger"`. | Browser-side JS/CDN asset loading. |
| 5 | `POST /api/auth/token` | **Partial** | Invalid creds → `401`. | Valid login → `200` (`access` + `refresh`), because eval actors have unusable passwords. |
| 6 | `POST /api/auth/token/refresh` | **No** | — | Not testable with eval actors alone (they don't receive refresh tokens). |
| 7 | `POST /api/eval/actors` | **Partial** | `201`, UUIDs, `token`, `capacity`, single-shot load seed. | `ENABLE_EVAL_ENDPOINTS=false` → `403` *(in `tests.py`)*; out-of-range counts/coords → `400`. |
| 8 | `POST /api/orders` | **Mostly** | Missing idem (`400`), oversized idem (`400`), mismatched total (`400`), restaurant role (`403`), create (`201` + contract), replay (`200`), payload mismatch (`409`). | Omitted `total` & numeric `price` *(now in `tests_audit.py`)*; empty `items` (`400`), bad coords/qty (`400`), unknown `restaurant_id` (`404`), `RIDER` role (`403`), concurrent duplicate create race. |
| 9 | `GET /api/orders/:id` | **Partial** | Unauth (`401`), non-UUID (`404`), owner customer (`200`), other customer (`403`), missing UUID (`404`). | Owning `RESTAURANT` (`200`), assigned `RIDER` (`200`), rider with unaccepted `PENDING` offer (`403`), unrelated rider (`403`), and JSON `404` when `DEBUG=false` *(all now in `tests_audit.py`)*; `ADMIN` (`200`), unrelated restaurant (`403`). |
| 10 | `POST /api/orders/:id/status` | **Mostly** | Illegal `PLACED→DELIVERED` (`409`), unpaid accept (`409`), `PLACED→CANCELLED` (`200`), `ACCEPTED→READY` (`200`, unassigned), wrong rider pickup (`403`), `PICKED_UP` (`200`), `DELIVERED` (`200`). | `READY→CANCELLED` via HTTP releasing reservation *(now in `tests_audit.py`)*; `ACCEPTED→CANCELLED`, `PICKED_UP→CANCELLED` (`409`), `DELIVERED→*` (`409`), wrong restaurant (`403`), customer marking `READY` (`403`), paid manual `PLACED→ACCEPTED` (`200`), invalid status string (`400`), missing order (`404`). |
| 11 | `POST /api/riders/:id/location` | **Mostly** | Wrong rider (`403`), valid (`200`) + 5s moving pings under load. | Asserting response body (`ttl_seconds==60`, echoed coords), unauth (`401`), missing rider (`404`), `CUSTOMER`/`RESTAURANT` (`403`), out-of-range `lat`/`lng` (`400`). |
| 12 | `GET /api/riders/:id/offers` | **Mostly** | Wrong rider (`403`), exact `{offer_id, order_id}` contract, polling under load, expiry & offline tests. | Unauth (`401`), missing rider (`404`), `CUSTOMER`/`RESTAURANT` (`403`). |
| 13 | `POST /api/riders/:id/offers/:offerId/accept` | **Mostly** | Valid (`200`), duplicate concurrent accept (`[200, 409]`), late expired accept (`409`). | Wrong rider (`403`), unknown `offer_id` (`404`), unauth (`401`), `RIDER_AT_CAPACITY` (`409`, *in `tests_concurrency.py`*), `ORDER_NOT_READY` (`409`), `ORDER_ALREADY_ASSIGNED` (`409`). |
| 14 | `GET /api/orders/:id/track` (SSE) | **Mostly** | `?token=` rejected (`401`), wrong customer (`403`), 2 concurrent streams (`snapshot`, `order.status`, `rider.location`, `eta.updated`, terminal `DELIVERED`), reconnect snapshot, non-blocking `/health`, optional `: keepalive`. | Missing header with no query param (`401`), `POST` (`405`), missing order (`404`), restaurant/assigned rider subscribing (`200`), connecting to already-`DELIVERED` order, strict monotonic ETA decrease & exact ping coordinate check. |
| 15 | `POST /api/payments/webhook` | **Mostly** | Forged HMAC (`401`), stale `-600s` (`401`), amount mismatch (`400`), 5× concurrent duplicate `event_id` (`200`), late `payment.failed` after `SUCCEEDED`, `payment.failed` on unpaid stays `PLACED`. | Missing/malformed `X-Signature` (`401`), future `+600s` timestamp (`401`), `payment.succeeded` on `CANCELLED` order *(all now in `tests_audit.py`)*; unknown `order_id` (`404`), invalid JSON/schema (`400`), second **new** `event_id` `payment.succeeded` on already-paid order, unknown `event_type`. |
| 16 | `POST /api/support/ask` | **Partial** | Wrong customer (`403`), `PLACED` (`PAYMENT_PENDING`), `DELIVERED` + prompt-injection test. | Missing order (`404`), empty/oversized `question` (`400`), `RESTAURANT`/`RIDER` (`403`), live checks on `ACCEPTED`/`READY`/`PICKED_UP` delay codes *(all 11 codes tested in `tests_audit.py`)*, prose-vs-status hallucination check. |

*(Service-only function `reject_offer()` in `apps/dispatch/services.py` has no HTTP endpoint; it is covered by Django's `tests_audit.py` when `--run-django-tests` is used.)*