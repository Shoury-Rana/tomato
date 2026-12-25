# Tomato Live — Data Model

All domain tables live in PostgreSQL (`config/settings.py`) and use **UUIDv4 primary keys** (`uuid.uuid4`, `editable=False`) across every entity.

## Entity-Relationship Diagram

```mermaid
erDiagram
    User ||--o| Customer : "customer_profile"
    User ||--o{ Restaurant : "restaurants (owner)"
    User ||--o| Rider : "rider_profile"

    Customer ||--o{ Order : "orders"
    Restaurant ||--o{ Order : "orders"
    Rider ||--o{ Order : "assigned_orders (nullable)"

    Order ||--o{ OrderEvent : "events"
    Order ||--o{ DispatchOffer : "dispatch_offers"
    Rider ||--o{ DispatchOffer : "dispatch_offers"
    Order ||--o{ DispatchJob : "dispatch_jobs"
    DispatchOffer ||--o{ DispatchJob : "jobs (nullable)"
    Order ||--o{ PaymentEvent : "payment_events"

    User {
        uuid id PK
        string username
        string role "CUSTOMER|RESTAURANT|RIDER|ADMIN"
    }
    Customer {
        uuid id PK
        uuid user_id FK "OneToOne"
        float default_lat
        float default_lng
        datetime created_at
    }
    Restaurant {
        uuid id PK
        uuid owner_id FK
        string name
        float lat
        float lng
        uint avg_prep_minutes "default 15"
        datetime created_at
    }
    Rider {
        uuid id PK
        uuid user_id FK "OneToOne"
        uint capacity "CHECK >= 1, default 2"
        uint active_orders_count "CHECK >= 0"
        uint reserved_orders_count "CHECK >= 0"
        float last_lat "nullable"
        float last_lng "nullable"
        datetime last_seen_at "nullable"
        datetime created_at
    }
    Order {
        uuid id PK
        uuid customer_id FK
        uuid restaurant_id FK
        uuid assigned_rider_id FK "nullable"
        string status "PLACED|ACCEPTED|READY|PICKED_UP|DELIVERED|CANCELLED"
        string payment_status "PENDING|SUCCEEDED|FAILED"
        decimal total "10,2"
        json items
        float delivery_lat
        float delivery_lng
        string idempotency_key "unique with customer"
        string request_hash "SHA-256 hex"
        datetime created_at
        datetime updated_at
        datetime accepted_at "nullable"
        datetime ready_at "nullable"
        datetime picked_up_at "nullable"
        datetime delivered_at "nullable"
        datetime cancelled_at "nullable"
    }
    OrderEvent {
        uuid id PK
        uuid order_id FK
        string from_status
        string to_status
        string actor_id
        string actor_role
        json metadata
        datetime created_at
    }
    DispatchOffer {
        uuid id PK
        uuid order_id FK
        uuid rider_id FK
        string status "PENDING|ACCEPTED|EXPIRED|REJECTED|CANCELLED"
        float distance_km
        datetime created_at
        datetime expires_at
        datetime responded_at "nullable"
    }
    DispatchJob {
        uuid id PK
        uuid order_id FK
        uuid offer_id FK "nullable"
        string job_type "DISPATCH_ORDER|EXPIRE_OFFER"
        string status "PENDING|RUNNING|DONE|FAILED"
        uint attempts
        uint max_attempts "default 20"
        datetime run_at
        datetime locked_at "nullable"
        string locked_by
        text last_error
        datetime created_at
        datetime updated_at
    }
    PaymentEvent {
        uuid id PK
        string event_id UK
        uuid order_id FK
        string event_type
        decimal amount "10,2"
        json raw_payload
        datetime processed_at
    }
```

---

## Models Reference

### 1. `User` (`apps/accounts/models.py`, table `users`)
Extends Django's `AbstractUser` (`AUTH_USER_MODEL = "accounts.User"`).

- **Fields:** `id` (UUID PK), `role` (`CharField(20)`, `UserRole` choices: `CUSTOMER`, `RESTAURANT`, `RIDER`, `ADMIN`, default `CUSTOMER`, `db_index=True`), plus inherited `AbstractUser` fields (`username`, `password`, etc.).
- **Lifecycle:** Eval users created via `POST /api/eval/actors` receive unusable passwords and immediately issued SimpleJWT access tokens containing `role` and `user_id` claims.

### 2. `Customer` (`apps/accounts/models.py`, table `customers`)
- **Fields:** `id` (UUID PK), `user` (`OneToOneField(User, CASCADE, related_name="customer_profile")`), `default_lat` (float, default `0.0`), `default_lng` (float, default `0.0`), `created_at`.

### 3. `Restaurant` (`apps/accounts/models.py`, table `restaurants`)
- **Fields:** `id` (UUID PK), `owner` (`ForeignKey(User, CASCADE, related_name="restaurants")`), `name` (`CharField(255)`), `lat` (float), `lng` (float), `avg_prep_minutes` (`PositiveIntegerField`, default `15`), `created_at`.
- **Note:** `lat`, `lng`, and `avg_prep_minutes` are used directly by `compute_order_eta` and `classify_delay_reason`.

### 4. `Rider` (`apps/accounts/models.py`, table `riders`)
Tracks both active deliveries and in-flight pending offer reservations.

- **Fields:**
  - `id` (UUID PK)
  - `user` (`OneToOneField(User, CASCADE, related_name="rider_profile")`)
  - `capacity` (`PositiveIntegerField`, default `2`)
  - `active_orders_count` (`PositiveIntegerField`, default `0`) — orders where this rider has **accepted** an offer and the order is not yet `DELIVERED` or `CANCELLED`.
  - `reserved_orders_count` (`PositiveIntegerField`, default `0`) — live `PENDING` offers held by this rider awaiting response/expiry.
  - `last_lat`, `last_lng`, `last_seen_at` (all nullable) — **populated only during `POST /api/eval/actors` seeding**, *not* updated on every 5s location ping (live location lives in Redis to reduce PostgreSQL write load).
  - `created_at`
- **Database CHECK constraints:**
  - `rider_capacity_gte_1`: `capacity >= 1`
  - `rider_active_orders_gte_0`: `active_orders_count >= 0`
  - `rider_reserved_orders_gte_0`: `reserved_orders_count >= 0`
  - `rider_active_orders_lte_capacity`: `active_orders_count <= capacity`
  - `rider_active_plus_reserved_lte_capacity`: `active_orders_count <= capacity - reserved_orders_count`
- **Lifecycle:**
  - Offer created: `reserved_orders_count += 1`
  - Offer accepted: `reserved_orders_count -= 1`, `active_orders_count += 1`
  - Offer expired / rejected / cancelled: `reserved_orders_count -= 1`
  - Assigned order `DELIVERED` or `CANCELLED`: `active_orders_count -= 1`

### 5. `Order` (`apps/orders/models.py`, table `orders`)
- **Fields:**
  - `id` (UUID PK)
  - `customer` (`ForeignKey(Customer, CASCADE, related_name="orders")`)
  - `restaurant` (`ForeignKey(Restaurant, CASCADE, related_name="orders")`)
  - `assigned_rider` (`ForeignKey(Rider, SET_NULL, null=True, blank=True, related_name="assigned_orders")`)
  - `status` (`OrderStatus`: `PLACED`, `ACCEPTED`, `READY`, `PICKED_UP`, `DELIVERED`, `CANCELLED`, default `PLACED`, `db_index=True`)
  - `payment_status` (`PaymentStatus`: `PENDING`, `SUCCEEDED`, `FAILED`, default `PENDING`, `db_index=True`)
  - `total` (`DecimalField(10, 2)`)
  - `items` (`JSONField`, default `list` of `{name, qty, price}`)
  - `delivery_lat`, `delivery_lng` (float)
  - `idempotency_key` (`CharField(255)`)
  - `request_hash` (`CharField(64)`) — SHA-256 hex digest of canonical JSON payload
  - Timestamps: `created_at`, `updated_at`, `accepted_at`, `ready_at`, `picked_up_at`, `delivered_at`, `cancelled_at`
- **Constraints & Indexes:**
  - `UniqueConstraint(fields=["customer", "idempotency_key"], name="unique_customer_idempotency_key")`
  - Index `(assigned_rider, status)` (speeds up active-order lookup on rider location pings)
  - Index `(status, created_at)`

### 6. `OrderEvent` (`apps/orders/models.py`, table `order_events`)
Append-only audit log of order status transitions and rider assignments.

- **Fields:** `id` (UUID PK), `order` (`FK(Order, CASCADE, related_name="events")`), `from_status`, `to_status`, `actor_id` (`CharField(64)`), `actor_role` (`CharField(20)`), `metadata` (`JSONField`), `created_at`.
- **Ordering:** `["created_at"]`.
- **Used by:** `get_order_timeline` tool in [apps/support/tools.py](../apps/support/tools.py).

### 7. `DispatchOffer` (`apps/dispatch/models.py`, table `dispatch_offers`)
Represents a time-limited offer of one `Order` to one `Rider` (`DISPATCH_OFFER_TTL_SECONDS`, default `30s`).

- **Fields:** `id` (UUID PK), `order` (`FK(Order, CASCADE)`), `rider` (`FK(Rider, CASCADE)`), `status` (`OfferStatus`: `PENDING`, `ACCEPTED`, `EXPIRED`, `REJECTED`, `CANCELLED`, default `PENDING`, `db_index=True`), `distance_km` (float), `created_at`, `expires_at` (`db_index=True`), `responded_at` (nullable).
- **Constraints & Indexes:**
  - **Partial unique constraint** `one_accepted_offer_per_order`: `UniqueConstraint(fields=["order"], condition=Q(status="ACCEPTED"))` — hard DB guarantee against double assignment.
  - **Unique constraint** `one_offer_per_order_rider`: `UniqueConstraint(fields=["order", "rider"])` — prevents offering the same order twice to the same rider.
  - Index `(rider, status, expires_at)` (serves `GET /api/riders/:id/offers`).
  - Index `(order, status)`.

### 8. `DispatchJob` (`apps/dispatch/models.py`, table `dispatch_jobs`)
PostgreSQL-backed transactional outbox and delayed job queue.

- **Fields:**
  - `id` (UUID PK)
  - `order` (`FK(Order, CASCADE, related_name="dispatch_jobs")`)
  - `offer` (`FK(DispatchOffer, CASCADE, null=True, blank=True, related_name="jobs")`)
  - `job_type` (`JobType`: `DISPATCH_ORDER`, `EXPIRE_OFFER`)
  - `status` (`JobStatus`: `PENDING`, `RUNNING`, `DONE`, `FAILED`, default `PENDING`, `db_index=True`)
  - `attempts` (`PositiveIntegerField`, default `0`)
  - `max_attempts` (`PositiveIntegerField`, default `20`)
  - `run_at` (`DateTimeField`, `db_index=True`)
  - `locked_at` (`DateTimeField`, nullable, `db_index=True`) — start of current worker lease
  - `locked_by` (`CharField(128)`, blank, default `""`) — worker fencing token (`worker-<pid>-<hex>`)
  - `last_error` (`TextField`, blank)
  - `created_at`, `updated_at`
- **Indexes:**
  - `(status, run_at)` — due `PENDING` job claiming
  - `(status, locked_at)` — expired `RUNNING` lease recovery

### 9. `PaymentEvent` (`apps/payments/models.py`, table `payment_events`)
Records every processed payment webhook event for strict idempotency.

- **Fields:** `id` (UUID PK), `event_id` (`CharField(255)`, `unique=True`, `db_index=True`), `order` (`FK(Order, CASCADE, related_name="payment_events")`), `event_type` (`CharField(100)`), `amount` (`DecimalField(10, 2)`), `raw_payload` (`JSONField`), `processed_at`.

---

## Redis Data Structures (Non-Relational)

Managed exclusively in [apps/tracking/geo.py](../apps/tracking/geo.py) (no relational mirror on every ping):

- `riders:geo` — Redis GEO sorted set storing `(lng, lat, rider_id)`.
- `rider:hb:<rider_id>` — Redis string (JSON `{rider_id, lat, lng, updated_at}`) with `EX 60` TTL (`RIDER_HEARTBEAT_TTL_SECONDS`).

See [REALTIME_AND_LOCATION.md](REALTIME_AND_LOCATION.md) for commands and lazy eviction behavior.
