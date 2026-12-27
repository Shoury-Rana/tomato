# Tomato Live — Future Optimization Baseline

Records the current Azure Docker Compose deployment as the optimization baseline. **No optimizations are implemented here.**

---

## 1. Current Resource Boundaries & Constraints

| Component | Current Configuration | Constraint |
| :--- | :--- | :--- |
| **Azure VM (`vps-1`)** | `Standard_B2ats_v2` (2 vCPU AMD, 1 GiB RAM + 2 GiB swap), `Malaysia West` | Burstable CPU credits; tight 1 GiB RAM shared across 4 containers + OS |
| **Web (`web`)** | `1` Uvicorn worker, `ASGI_SYNC_EXECUTOR_WORKERS=8` | Single Python process / GIL; in-memory `OrderEventHub` |
| **PostgreSQL (`postgres`)** | `postgres:17-alpine`, `shared_buffers=64MB`, `max_connections=40`, `CONN_MAX_AGE=60` | Tuned low to fit 1 GiB VM RAM |
| **Redis (`redis`)** | `redis:8-alpine`, `--maxmemory 96mb`, `noeviction` | Plenty for thousands of riders, bounded to protect host RAM |
| **Caddy (`caddy`)** | `caddy:2-alpine`, `flush_interval -1`, Cloudflare DNS-only | Direct internet scanner `404` hits reach Django unless allowlisted |
| **Dispatch Worker** | `1` daemon thread, `0.5s` poll, `60s` lease, `15s` reaper | Sequential job processing; `2 QPS` idle polling against local Postgres |

---

## 2. Observed Bottlenecks vs. Hypothetical Concerns

### Observed / Verified
1. **Per-ping PostgreSQL queries (Code-verified):** Every `POST /api/riders/:id/location` executes 1 JWT user lookup, 1 `Rider` lookup, and 1 active `Order` query (`~60 QPS` at 100 riders pinging every `5s`).
2. **Threadpool / GIL contention under burst (Local benchmark):** Heavy simultaneous rider polling + order creation bursts push tail latency (`p95`) up while preserving zero double assignments and zero capacity violations.
3. **1 GiB RAM ceiling on `Standard_B2ats_v2`:** Sustained high-concurrency benchmarks (`high` preset: `150r / 500o`) can push memory into swap if Postgres/Redis/worker concurrency grow unchecked.
4. **Scanner `404` log noise (Live Azure):** Automated Certificate Transparency scanners probe `/.env`, `/.git`, `/wp-*`, etc.; currently harmless (`404`s) but wake Django briefly.
5. **Historical cloud ceiling (Retired Render Free `0.1 vCPU` + Neon + Upstash):** Capped at `12.09 req/s` (`116/300` delivered in `120s`), which motivated the move to Azure VM + Docker Compose.

### Hypothetical Future Scaling Concerns (Not Yet Observed on Azure)
- Single dispatch worker thread falling behind at `>50–100` concurrent `READY` events/second.
- Exhausting B-series CPU burst credits under sustained load (monitor `CPU Credits Remaining` in Azure Metrics).
- UUID index fragmentation at multi-million row scale.

---

## 3. Potential Optimization Directions (Ranked by Impact / Complexity)

| Rank | Optimization | Expected Impact | Complexity | Trade-Off |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Path allowlist in `caddy/Caddyfile`** (`/health`, `/docs`, `/api/*` → proxy; everything else → `abort`) | Drops scanner CPU/egress/log noise to near zero | Trivial | Double-check exact public route list before reloading |
| **2** | **Switch `postgres` to free Azure Flexible Server `B1ms`** *(if VM RAM ever gets tight)* | Frees Postgres RAM on VM (`3 GiB` total across VM+DB) at `~$3.65/mo` | Low | Adds ~1–2 ms intra-region DB RTT + firewall/SSL config |
| **3** | **Avoid redundant DB queries on `POST /api/riders/:id/location`** (rider ownership from JWT claim + short-TTL active order cache) | Cuts ~60 QPS on location pings | Low–Medium | Slight invalidation complexity on assignment |
| **4** | **Switch `pyproject.toml` to `psycopg[binary]>=3.3.11`** | Uses Cython libpq wrapper; removes `libpq5` APT step | Trivial | Slightly larger wheel |
| **5** | **Tune `ASGI_SYNC_EXECUTOR_WORKERS` (test `8` vs `12`)** & add simple rate limiting (Bonus) | Better burst tuning + abuse protection on public endpoints | Low | Higher RAM/DB connections at `12` |
| **6** | **Exponential idle backoff in dispatch worker** | Slightly lower idle CPU/DB activity | Low–Medium | Slightly slower wake if driven by external worker |
| **7** | **Redis Pub/Sub backend for `OrderEventHub`** | Required for multi-worker / horizontal scaling | Medium | Extra serialization & complexity |

---

## 4. Correctness Invariants That Must Never Regress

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