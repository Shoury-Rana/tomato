# Tomato Live — Core Business Workflows

This document traces the end-to-end execution paths across modules. For endpoint schemas see [API_REFERENCE.md](API_REFERENCE.md); for locking internals see [CONCURRENCY_AND_DISPATCH.md](CONCURRENCY_AND_DISPATCH.md).

---

## 1. Customer Order Creation and Idempotency

1. Client calls `POST /api/orders` with `Authorization: Bearer <customer_jwt>` and required `Idempotency-Key` header.
2. `OrderListCreateView.post` ([apps/orders/views.py](../apps/orders/views.py)) checks `request.user.role == CUSTOMER` and validates `Idempotency-Key` is non-empty.
3. `CreateOrderSerializer.validate` ([apps/orders/serializers.py](../apps/orders/serializers.py)) computes `sum(item["price"] * item["qty"])` quantized to `0.01`. If the client supplies `total`, it rejects any mismatch (`400`).
4. `_compute_request_hash` hashes the canonical JSON payload (`restaurant_id`, `items`, `total`, `delivery_lat`, `delivery_lng`) with SHA-256.
5. Fast-path check queries `Order(customer, idempotency_key)`:
   - Same hash → returns `200 OK` with existing order.
   - Different hash → returns `409 IDEMPOTENCY_KEY_REUSED`.
6. Inside `transaction.atomic()`, inserts `Order(status=PLACED, payment_status=PENDING)` and initial `OrderEvent`. If a concurrent duplicate races past the fast-path check, PostgreSQL raises `IntegrityError` on `unique_customer_idempotency_key`; the handler re-reads the winning row and returns `200` (matching hash) or `409` (mismatched hash).

---

## 2. Payment Webhook Verification and Processing

```mermaid
sequenceDiagram
    participant Provider as Payment Provider
    participant API as PaymentWebhookView
    participant PG as PostgreSQL
    participant Hub as OrderEventHub

    Provider->>API: POST /api/payments/webhook (X-Signature: t=...,v1=...)
    API->>API: verify_webhook_signature(raw_body, header, secret, 300s)
    alt Invalid HMAC or stale timestamp
        API-->>Provider: 401 INVALID_WEBHOOK_SIGNATURE
    end
    API->>PG: Check PaymentEvent(event_id)
    alt Already processed (fast path)
        API-->>Provider: 200 {"status": "already_processed"}
    end
    API->>PG: BEGIN; SELECT Order FOR UPDATE
    API->>PG: Verify amount == order.total (Decimal)
    API->>PG: INSERT PaymentEvent(event_id unique)
    API->>PG: Set payment_status=SUCCEEDED; PLACED -> ACCEPTED; INSERT OrderEvent
    API->>PG: COMMIT
    PG-->>Hub: transaction.on_commit -> publish order.status
    API-->>Provider: 200 {"status": "processed"}
```

- Signature verification (`verify_webhook_signature` in [apps/payments/verifier.py](../apps/payments/verifier.py)) parses `t=<unix>,v1=<hex>`, rejects `|now - t| > PAYMENT_WEBHOOK_TOLERANCE_SECONDS` (`300s`, covering both past and future skew), and compares `HMAC-SHA256(secret, "<t>." + raw_body)` using constant-time `hmac.compare_digest`.
- Duplicate `event_id` races are handled by catching `IntegrityError` on `PaymentEvent.event_id`'s unique constraint and returning `200 {"status": "already_processed"}`.
- `payment.succeeded` on a `CANCELLED` order records `payment_status = SUCCEEDED` without resurrecting `order.status`.
- `payment.failed` sets `order.payment_status = FAILED` (unless already `SUCCEEDED`) without changing `order.status`.

---

## 3. Order State Machine and Legal Transitions

Defined in [apps/orders/state_machine.py](../apps/orders/state_machine.py):

```mermaid
stateDiagram-v2
    [*] --> PLACED: POST /api/orders
    PLACED --> ACCEPTED: payment.succeeded webhook (or restaurant/admin if paid)
    ACCEPTED --> READY: restaurant/admin (enqueues DispatchJob)
    READY --> PICKED_UP: assigned rider/admin
    PICKED_UP --> DELIVERED: assigned rider/admin (frees rider load)
    PLACED --> CANCELLED: customer/restaurant/admin
    ACCEPTED --> CANCELLED: customer/restaurant/admin
    READY --> CANCELLED: restaurant/admin (releases offers & rider load)
```

| From → To | Permitted Roles | Ownership Check |
| :--- | :--- | :--- |
| `PLACED → ACCEPTED` | `RESTAURANT`, `ADMIN` (or payment webhook system path) | Owning restaurant; **requires `payment_status == SUCCEEDED`** |
| `ACCEPTED → READY` | `RESTAURANT`, `ADMIN` | Owning restaurant |
| `READY → PICKED_UP` | `RIDER`, `ADMIN` | Must be `order.assigned_rider` |
| `PICKED_UP → DELIVERED` | `RIDER`, `ADMIN` | Must be `order.assigned_rider` |
| `PLACED → CANCELLED` | `CUSTOMER`, `RESTAURANT`, `ADMIN` | Owner customer or owning restaurant |
| `ACCEPTED → CANCELLED` | `CUSTOMER`, `RESTAURANT`, `ADMIN` | Owner customer or owning restaurant |
| `READY → CANCELLED` | `RESTAURANT`, `ADMIN` | Owning restaurant |

`DELIVERED` and `CANCELLED` are terminal states.

---

## 4. Rider Location Ingestion and Online/Offline Detection

1. Rider calls `POST /api/riders/:id/location` with `{lat, lng}`.
2. `RiderLocationView.post` ([apps/tracking/views.py](../apps/tracking/views.py)) checks rider ownership (`403` for another rider).
3. `update_rider_location` ([apps/tracking/geo.py](../apps/tracking/geo.py)) executes a Redis pipeline:
   - `GEOADD riders:geo lng lat rider_id`
   - `SET rider:hb:<rider_id> '{"rider_id":...,"lat":...,"lng":...,"updated_at":...}' EX 60`
4. Queries active assigned orders (`ACCEPTED`, `READY`, `PICKED_UP`), calls `compute_order_eta(order, loc)`, and publishes `rider.location` and `eta.updated` events to `OrderEventHub`.
5. **Offline detection:** If a rider stops pinging for `60s`, Redis automatically expires `rider:hb:<rider_id>`. When `find_nearest_online_riders` runs `GEOSEARCH` + pipelined `MGET`, any rider missing its heartbeat key is skipped and lazily removed via `ZREM riders:geo`.

---

## 5. Async Dispatch, Offer Reservation, Acceptance, Expiry, and Reassignment

```mermaid
sequenceDiagram
    participant Rest as Restaurant
    participant API as OrderStatusView
    participant PG as PostgreSQL
    participant Worker as Dispatch Worker
    participant Redis as Redis GEO
    participant Rider as Rider

    Rest->>API: POST /api/orders/:id/status {status: READY}
    API->>PG: BEGIN; UPDATE Order=READY; INSERT DispatchJob(DISPATCH_ORDER); COMMIT
    API-->>Rest: 200 (assigned_rider_id=null)
    PG-->>Worker: on_commit -> notify_worker()

    Worker->>PG: Claim job (FOR UPDATE SKIP LOCKED + lease)
    Worker->>Redis: GEOSEARCH riders:geo + MGET rider:hb:*
    Worker->>PG: Lock Order -> Rider (skip_locked) where active+reserved < capacity
    Worker->>PG: reserved_orders_count += 1; INSERT DispatchOffer(PENDING, +30s); INSERT EXPIRE_OFFER job

    alt Rider accepts before expiry
        Rider->>API: POST /api/riders/:id/offers/:offerId/accept
        API->>PG: Lock Order -> Rider -> Offer
        API->>PG: Offer=ACCEPTED; Order.assigned_rider=Rider; reserved-=1; active+=1
        API->>PG: Cancel other PENDING offers & jobs
        API-->>Rider: 200 OK
    else Offer expires (30s)
        Worker->>PG: Claim EXPIRE_OFFER job
        Worker->>PG: Lock Order -> Rider -> Offer
        Worker->>PG: Offer=EXPIRED; reserved-=1; INSERT new DISPATCH_ORDER job
    end
```

- **No riders available:** `create_next_offer_for_order` enqueues a retry `DispatchJob(DISPATCH_ORDER)` with exponential backoff `(1, 1, 2, 2, 4, 6, 12) × DISPATCH_RETRY_BACKOFF_SECONDS` (default `5s`, capped at `60s`), stopping cleanly at `MAX_DISPATCH_ATTEMPTS = 10` (~`260s` across retries) or `MAX_DISPATCH_AGE_SECONDS = 600`.
- **Late accept of expired offer:** `accept_offer` updates `offer.status = EXPIRED`, decrements `reserved_orders_count`, enqueues a new `DISPATCH_ORDER` job, registers `transaction.on_commit(notify_worker)`, commits, and then raises `409 OFFER_EXPIRED` after the transaction exits.
- **Offer rejection:** `reject_offer()` (service-level, tested in [tests_audit.py](../apps/dispatch/tests_audit.py)) marks `REJECTED`, decrements `reserved_orders_count`, re-enqueues `DISPATCH_ORDER`, and wakes the worker via `transaction.on_commit(notify_worker)`.

---

## 6. Order Cancellation and Resource Release

Inside `transition_order_status` ([apps/orders/state_machine.py](../apps/orders/state_machine.py)):
1. Sets `order.status = CANCELLED`, `cancelled_at = now`, logs `OrderEvent`.
2. Calls `release_pending_offers_for_order(order, new_status=OfferStatus.CANCELLED, now=now)` which locks affected riders in ascending UUID order, marks open offers `CANCELLED`, and decrements each rider's `reserved_orders_count`.
3. Marks `JobStatus.PENDING` `DispatchJob` rows for the order `JobStatus.DONE`.
4. If `order.assigned_rider_id` is set, locks the `Rider` and decrements `active_orders_count`.
5. Publishes terminal `order.status` event on commit.

---

## 7. Live Tracking and ETA Updates

```mermaid
sequenceDiagram
    participant Cust as Customer Client
    participant SSE as order_track_sse_view
    participant PG as PostgreSQL
    participant Redis as Redis
    participant Hub as OrderEventHub

    Cust->>SSE: GET /api/orders/:id/track (Authorization: Bearer ...)
    SSE->>PG: Authenticate JWT & authorize owner/restaurant/rider/admin
    SSE->>Redis: Fetch rider:hb:<id> (if assigned)
    SSE->>Hub: subscribe(order_id) -> asyncio.Queue
    SSE-->>Cust: event: snapshot (status, rider_location, eta)
    loop While order not terminal
        alt Event arrives
            Hub-->>SSE: queue.get()
            SSE-->>Cust: event: order.status / rider.location / eta.updated
        else 15s timeout
            SSE-->>Cust: : keepalive
        end
    end
    SSE->>Hub: unsubscribe(order_id, queue)
```

On disconnect or terminal `DELIVERED`/`CANCELLED`, `finally` always calls `event_hub.unsubscribe(oid, queue)`.

---

## 8. AI Support and Delay Classification

1. Owner customer or admin calls `POST /api/support/ask` with `{order_id, question}`.
2. `answer_support_question` ([apps/support/llm.py](../apps/support/llm.py)) computes baseline DB `status_data` and `delay_data`.
3. If `LLM_API_KEY` is set, calls `LLM_BASE_URL` via `httpx` with `tool_choice="required"` on turn 1 (`"auto"` on turns 2–3, max 3 turns), executes requested read-only tools from [apps/support/tools.py](../apps/support/tools.py), and records an audit list `tool_calls`.
4. If `LLM_API_KEY` is blank, the LLM errors out, or no tool was called, `_deterministic_answer` runs `get_order_status`, `get_rider_eta`, and `classify_delay_reason` directly and returns `mode="deterministic_fallback"`.