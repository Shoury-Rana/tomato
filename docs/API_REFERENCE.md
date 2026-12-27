# Tomato Live — API Reference

All DRF endpoints use a **consistent error envelope** implemented by `api_exception_handler` in [apps/common/exceptions.py](../apps/common/exceptions.py). Custom `handler404` / `handler500` handlers in [config/urls.py](../config/urls.py) also return this exact JSON envelope for unknown `/api/*` paths, non-UUID `/api/*` path params, and unhandled `/api/*` server errors when `DEBUG=false`:

```json
{
  "error": {
    "code": "ERROR_CODE",
    "message": "Human-readable message.",
    "details": {}
  }
}
```

Default authentication is `JWTAuthentication` (`Authorization: Bearer <token>`). Token lifetime is `24h` (access) / `7d` (refresh).

---

## Infrastructure & Documentation

### `GET /health`
- **Auth:** Public (`AllowAny`, no auth classes).
- **Behavior:** Runs `SELECT 1` on PostgreSQL and `PING` on Redis (`apps/common/views.py`).
- **Response (`200` healthy / `503` degraded):**
  ```json
  {"status": "ok", "database": "ok", "redis": "ok"}
  ```

### `GET /api/schema` & `GET /docs`
- **Auth:** Public.
- **Behavior:** `drf-spectacular` `SpectacularAPIView` serves the OpenAPI 3 YAML/JSON schema at `/api/schema`. `SpectacularSwaggerView` renders interactive Swagger UI at `/docs` (loading UI assets from CDN).

---

## Authentication & Eval Seeding

### `POST /api/auth/token` & `POST /api/auth/token/refresh`
- **Auth:** Public.
- **Implementation:** Standard `simplejwt` `TokenObtainPairView` / `TokenRefreshView` (`apps/accounts/urls.py`).

### `POST /api/eval/actors` *(Automated Test Hook)*
- **Auth:** Public, **gated by `ENABLE_EVAL_ENDPOINTS=True`** (defaults to `False`; returns `403 EVAL_DISABLED` when off).
- **Request:**
  ```json
  {
    "riders": 2,
    "restaurants": 1,
    "customers": 1,
    "near": {"lat": 12.9716, "lng": 77.5946},
    "rider_capacity": 2
  }
  ```
  - Validation: `riders` `0–500`, `restaurants` `0–100`, `customers` `0–500`, `rider_capacity` `1–20` (default `2`), `lat` `-90..90`, `lng` `-180..180`.
- **Response (`201 Created`):**
  ```json
  {
    "riders": [{"id": "<uuid>", "token": "<jwt>", "capacity": 2}],
    "restaurants": [{"id": "<uuid>", "token": "<jwt>"}],
    "customers": [{"id": "<uuid>", "token": "<jwt>"}]
  }
  ```
- **Side effects (synchronous):** Bulk-creates `User`, `Rider`, `Restaurant`, `Customer` rows inside `transaction.atomic()` with slight coordinate jitter around `near`. After commit, registers all seeded riders in Redis GEO + heartbeat TTL in **one single pipeline** via `update_rider_locations_batch()`.

---

## Orders

### `POST /api/orders`
- **Auth:** Bearer JWT, role **`CUSTOMER`** only (`403 FORBIDDEN` otherwise).
- **Required Header:** `Idempotency-Key: <string>` (`400 MISSING_IDEMPOTENCY_KEY` if missing/blank; max `255` chars).
- **Request:**
  ```json
  {
    "restaurant_id": "<uuid>",
    "items": [{"name": "Biryani", "qty": 1, "price": "250.00"}],
    "total": "250.00",
    "delivery_lat": 12.9816,
    "delivery_lng": 77.6046
  }
  ```
  - `items`: non-empty list; `qty` `1–100` (default `1`); `price >= 0.00` (string or numeric).
  - `total`: optional; if omitted, computed server-side; if supplied, **must match `sum(item.price * item.qty)`** rounded to `0.01` (`400 VALIDATION_ERROR` if mismatched). Must be `> 0`.
- **Response:** `201 Created` (new order) or `200 OK` (idempotent replay). Always includes top-level `id`, `status`, and `total` (float):
  ```json
  {
    "id": "<uuid>",
    "status": "PLACED",
    "payment_status": "PENDING",
    "total": 250.0,
    "customer_id": "<uuid>",
    "restaurant_id": "<uuid>",
    "assigned_rider_id": null,
    "items": [{"name": "Biryani", "qty": 1, "price": "250.00"}],
    "delivery_lat": 12.9816,
    "delivery_lng": 77.6046,
    "created_at": "...",
    "updated_at": "...",
    "accepted_at": null,
    "ready_at": null,
    "picked_up_at": null,
    "delivered_at": null,
    "cancelled_at": null
  }
  ```
- **Errors:** `400` missing key / invalid payload / mismatched total, `403` non-customer, `404` restaurant or customer profile not found, `409 IDEMPOTENCY_KEY_REUSED` if same key is reused with a different SHA-256 request hash.
- **Side effects (synchronous):** Inserts `Order` and initial `OrderEvent`. Catches `IntegrityError` under concurrent duplicate submits and returns the existing row if the hash matches.

### `GET /api/orders/<uuid:order_id>`
- **Auth:** Owner `CUSTOMER`, owning `RESTAURANT`, assigned `RIDER`, or `ADMIN` (`403` otherwise, including a rider holding only an unaccepted `PENDING` offer; `404` if missing or non-UUID when `DEBUG=false`).
- **Response (`200 OK`):** Same `OrderSerializer` payload as above.

### `POST /api/orders/<uuid:order_id>/status`
- **Auth:** Role- and ownership-checked per `(from_status, to_status)` transition (see [CORE_FLOWS.md](CORE_FLOWS.md)).
- **Request:** `{"status": "READY"}` (one of `OrderStatus`).
- **Response (`200 OK`):** Updated `OrderSerializer` payload.
- **Errors:**
  - `403 FORBIDDEN_TRANSITION` / `FORBIDDEN`: disallowed role or non-owner.
  - `404 NOT_FOUND`: order missing.
  - `409 INVALID_TRANSITION`: illegal state jump (e.g., `PLACED → DELIVERED`).
  - `409 PAYMENT_REQUIRED`: `PLACED → ACCEPTED` attempted while `payment_status != "SUCCEEDED"`.
- **Side effects:**
  - Locks `Order` with `select_for_update(of=("self",))` (avoids PostgreSQL outer-join `FOR UPDATE` error on nullable `assigned_rider`).
  - Writes `OrderEvent`.
  - On `→ READY` (when unassigned): inserts `DispatchJob(DISPATCH_ORDER, run_at=now)` **in the same DB transaction** and calls `notify_worker()` on `transaction.on_commit()`. **Dispatch never executes inside the HTTP request.**
  - On `→ DELIVERED` or `→ CANCELLED`: calls `release_pending_offers_for_order(...)`, marks `JobStatus.PENDING` `DispatchJob`s `JobStatus.DONE`, and decrements `rider.active_orders_count` if a rider was assigned.
  - Publishes `order.status` SSE event on `transaction.on_commit()`.

---

## Rider Location & Dispatch Offers

### `POST /api/riders/<uuid:rider_id>/location`
- **Auth:** Owning `RIDER` or `ADMIN` (`403 FORBIDDEN` for another rider).
- **Request:** `{"lat": 12.9716, "lng": 77.5946}` (`lat -90..90`, `lng -180..180`).
- **Response (`200 OK`):**
  ```json
  {"rider_id": "<uuid>", "lat": 12.9716, "lng": 77.5946, "updated_at": 1766680000.12, "ttl_seconds": 60}
  ```
- **Side effects (synchronous):** Pipelines `GEOADD riders:geo` and `SET rider:hb:<id> EX 60` in Redis. Queries active assigned orders (`ACCEPTED`, `READY`, `PICKED_UP`) in Postgres, recalculates ETA, and publishes `rider.location` + `eta.updated` to `OrderEventHub`.

### `GET /api/riders/<uuid:rider_id>/offers` *(Automated Test Hook)*
- **Auth:** Owning `RIDER` or `ADMIN`.
- **Response (`200 OK`):** Only `PENDING` offers with `expires_at > now`:
  ```json
  {"offers": [{"offer_id": "<uuid>", "order_id": "<uuid>"}]}
  ```

### `POST /api/riders/<uuid:rider_id>/offers/<uuid:offer_id>/accept`
- **Auth:** Owning `RIDER` or `ADMIN`.
- **Request:** Empty body.
- **Response (`200 OK`):**
  ```json
  {
    "offer_id": "<uuid>",
    "order_id": "<uuid>",
    "rider_id": "<uuid>",
    "status": "READY",
    "offer_status": "ACCEPTED"
  }
  ```
- **Errors:** `403 FORBIDDEN` (wrong rider), `404 OFFER_NOT_FOUND`, `409 OFFER_NOT_PENDING`, `409 OFFER_EXPIRED`, `409 ORDER_NOT_READY`, `409 ORDER_ALREADY_ASSIGNED`, `409 RIDER_AT_CAPACITY`, `409 ASSIGNMENT_CONFLICT`.
- **Concurrency:** Executes `accept_offer()` locking `Order → Rider → DispatchOffer`. Expired/cancelled offer updates and reservation releases commit before raising the deferred `409` error (and late-expired accepts wake the dispatch worker on commit). Publishes `order.status` SSE event on commit.

*(Note: `reject_offer()` exists as a service function in [apps/dispatch/services.py](../apps/dispatch/services.py) and is tested, though no HTTP reject endpoint is exposed.)*

---

## Live Tracking (SSE)

### `GET /api/orders/<uuid:order_id>/track`
- **Auth:** **Strictly `Authorization: Bearer <token>` header.** Query-string tokens (e.g., `?token=...`) are intentionally rejected with `401 UNAUTHORIZED`. Permitted: owner `CUSTOMER`, owning `RESTAURANT`, assigned `RIDER`, or `ADMIN` (`403` otherwise).
- **Content-Type:** `text/event-stream`, headers `Cache-Control: no-cache`, `X-Accel-Buffering: no`.
- **Event sequence & format:**
  - `event: snapshot` — emitted immediately on connect (and reconnect), containing current order `status`, `payment_status`, `assigned_rider_id`, `rider_location`, `eta`, `restaurant`, `destination`.
  - `event: order.status` — emitted on status changes and rider assignment.
  - `event: rider.location` — emitted on each assigned rider location ping (`order_id`, `rider_id`, `lat`, `lng`, `updated_at`).
  - `event: eta.updated` — emitted alongside location pings (`order_id`, `status`, `eta`).
  - `: keepalive\n\n` — SSE comment emitted every `SSE_KEEPALIVE_SECONDS` (default `15s`).
- **Terminal events:** Closes cleanly after emitting `snapshot` or `order.status` when status is `DELIVERED` or `CANCELLED`.
- **Reconnect behavior:** Reconnecting issues a fresh DB/Redis `snapshot` event with current state (no historical replay).

---

## Payments

### `POST /api/payments/webhook` *(Automated Test Hook)*
- **Auth:** Public (`AllowAny`), verified via HMAC-SHA256 header.
- **Required Header:** `X-Signature: t=<unix_seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw_body>")>`
- **Secret env var:** `PAYMENT_WEBHOOK_SECRET` (set to `whsec_aiopen_r2_test` for evaluation).
- **Replay window:** `PAYMENT_WEBHOOK_TOLERANCE_SECONDS` (default `300s`, rejecting both past and future skew).
- **Request:**
  ```json
  {
    "id": "evt_123",
    "type": "payment.succeeded",
    "data": {"order_id": "<uuid>", "amount": "250.00"}
  }
  ```
- **Responses:**
  - `200 OK` (`processed`): first valid delivery; updates `payment_status=SUCCEEDED` and transitions `PLACED → ACCEPTED` atomically (does not resurrect `CANCELLED` orders).
  - `200 OK` (`{"status": "already_processed", "event_id": "..."}`): idempotent replay of an existing `event_id` (no side effects).
  - `401 INVALID_WEBHOOK_SIGNATURE`: missing/malformed header, stale/future timestamp (`|now - t| > 300`), or bad HMAC digest.
  - `400 AMOUNT_MISMATCH`: `amount != order.total` (exact `Decimal` comparison).
  - `404 ORDER_NOT_FOUND`: unknown `order_id`.

---

## AI Support

### `POST /api/support/ask`
- **Auth:** Owner `CUSTOMER` or `ADMIN` (`403 FORBIDDEN` otherwise).
- **Request:** `{"order_id": "<uuid>", "question": "Where is my order?"}` (`question` 1–1000 chars).
- **Response (`200 OK`):**
  ```json
  {
    "order_id": "<uuid>",
    "status": "DELIVERED",
    "answer": "Your order ... has been delivered.",
    "delay_reason": {
      "reason_code": "DELIVERED",
      "severity": "info",
      "explanation": "The order has already been delivered."
    },
    "tool_calls": [{"tool": "get_order_status", "result": {}}],
    "mode": "llm_tool_calling"
  }
  ```
  - `mode` is `"llm_tool_calling"` when the configured LLM succeeded after invoking at least one tool, or `"deterministic_fallback"` when `LLM_API_KEY` is empty or the upstream LLM call failed.