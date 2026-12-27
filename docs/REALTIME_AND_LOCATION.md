# Tomato Live — Realtime Tracking and Location Store

Covers [apps/tracking/geo.py](../apps/tracking/geo.py), [apps/tracking/eta.py](../apps/tracking/eta.py), [apps/tracking/hub.py](../apps/tracking/hub.py), [apps/tracking/views.py](../apps/tracking/views.py), and [apps/common/geo_math.py](../apps/common/geo_math.py).

---

## 1. Redis GEO Store and Heartbeat Expiration

Two Redis keys power live rider tracking and dispatch discovery:

| Key | Type | TTL | Contents |
| :--- | :--- | :--- | :--- |
| `riders:geo` | Sorted set (GEO) | None (lazy eviction) | Member `rider_id`, score encoded from `(lng, lat)` |
| `rider:hb:<rider_id>` | String (JSON) | `EX 60` (`RIDER_HEARTBEAT_TTL_SECONDS`) | `{"rider_id": str, "lat": float, "lng": float, "updated_at": float}` |

### Location Ingestion (`update_rider_location` & `update_rider_locations_batch`)
Riders ping `POST /api/riders/:id/location` (target cadence: every `5 seconds`). Writes use a single non-transactional pipeline:
```python
pipe.geoadd("riders:geo", (float(lng), float(lat), str(rider_id)))
pipe.set(f"rider:hb:{rider_id}", json.dumps(payload), ex=60)
pipe.execute()
```
During actor seeding (`POST /api/eval/actors`), `update_rider_locations_batch(entries)` writes all seeded riders' `GEOADD` and `SET ... EX 60` commands in **one single Redis pipeline**.
Note Redis GEO coordinate order is **`(longitude, latitude)`**, not `(lat, lng)`.

### Offline Detection and Nearest-Rider Queries (`find_nearest_online_riders`)
1. Executes `GEOSEARCH riders:geo FROMLONLAT lng lat BYRADIUS radius_km km ASC COUNT (limit + len(exclude)) WITHDIST`.
2. Pipelines a single `MGET` across all candidate `rider:hb:<rider_id>` keys.
3. Any candidate whose heartbeat key is missing (silent for `> 60s`) or contains invalid JSON is excluded from results and collected into `stale_ids`.
4. If `stale_ids` is non-empty, lazily executes `ZREM riders:geo *stale_ids`.

**Why PostgreSQL is not updated on every ping:** `Rider.last_lat`, `last_lng`, and `last_seen_at` are populated only during `POST /api/eval/actors`. Avoiding `UPDATE riders` on every 5s ping reduces write load on PostgreSQL. However, `RiderLocationView.post` *does* still query PostgreSQL for JWT user auth, the `Rider` row, and active assigned orders (currently queried even when `rider.active_orders_count == 0`).

**Stale GEO members note:** Because Redis sorted sets cannot attach per-member TTLs, expired riders remain in `riders:geo` (~50 bytes each) until a `GEOSEARCH` query visits that zone/rank window and evicts them via `ZREM`. Repeated load tests without `FLUSHDB` therefore show `zcard("riders:geo") > dbsize - 1` until searched or flushed.

---

## 2. Dynamic Two-Leg ETA Calculation

Implemented in `compute_order_eta(order, rider_location)` ([apps/tracking/eta.py](../apps/tracking/eta.py)) using Haversine great-circle distance ([apps/common/geo_math.py](../apps/common/geo_math.py)):

- Constants (env-configurable):
  - `ETA_ROAD_FACTOR = 1.3` (straight-line → estimated road distance multiplier)
  - `ETA_AVG_SPEED_KMH = 25.0`
  - Travel time minimum: `1.0` minute per leg; `eta_seconds` floored at `60` for non-terminal orders.
- Cases:
  - **`DELIVERED` / `CANCELLED`:** `eta_minutes: 0`, `eta_seconds: 0`, `distance_km: 0.0`, `basis: "terminal"`.
  - **`PICKED_UP` with online rider:** `rider → customer` (`basis: "rider_to_customer"`).
  - **`PICKED_UP` with offline rider:** fallback `restaurant → customer` (`basis: "restaurant_to_customer_fallback"`).
  - **Before `PICKED_UP` with online rider:** `max(rider→restaurant, remaining_prep) + (restaurant→customer)` (`basis: "rider_to_restaurant_to_customer"`).
    - `remaining_prep` is `0` when `READY`, or `max(0, avg_prep_minutes - elapsed_since_accepted)` when `ACCEPTED`.
  - **Before `PICKED_UP` without online rider:** `remaining_prep + (restaurant→customer)` (`basis: "prep_plus_delivery_estimate"`).

---

## 3. In-Process Async Event Hub (`OrderEventHub`)

Implemented in [apps/tracking/hub.py](../apps/tracking/hub.py) as a module-level singleton `event_hub`:

- **Data structure:** `dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]]` protected by a `threading.Lock`.
- **Queue capacity:** Bounded at `maxsize=100` per subscriber. If a slow client falls behind and the queue is full, `_enqueue` drops the oldest queued message (`get_nowait()`) and inserts the latest event so real-time tracking stays fresh instead of growing memory unboundedly.
- **Sync-to-async publishing:** Sync DRF views and the dispatch worker thread call `event_hub.publish(order_id, event_type, data)`. It snapshots target `(loop, queue)` pairs under the lock, checks `not loop.is_closed()`, and calls `loop.call_soon_threadsafe(self._enqueue, queue, message)` wrapped in `try/except RuntimeError` to guard against event-loop shutdown races.

---

## 4. Async SSE Implementation (`order_track_sse_view`)

Implemented in [apps/tracking/views.py](../apps/tracking/views.py):

- Runs directly as an `async def` Django view on Uvicorn's event loop (does not consume `ThreadedASGIHandler` worker threads).
- **Auth:** Strictly reads `Authorization: Bearer <token>` header and runs `_authenticate_bearer_sync` via `sync_to_async`. Query-string tokens are **not** supported.
- **Authorization & initial snapshot:** Subscribes `queue = event_hub.subscribe(oid)` *before* running `_load_order_and_snapshot_sync` so no event can be missed between reading PostgreSQL and subscribing. Verifies owner customer / owning restaurant / assigned rider / admin, reads Redis heartbeat if a rider is assigned, and computes the initial ETA.
- **Stream loop:**
  1. Immediately yields `event: snapshot`. If status is already terminal (`DELIVERED`/`CANCELLED`), returns immediately.
  2. Loops on `await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SECONDS)` (`15s`).
  3. Yields `event: <type>\ndata: <json>\n\n` on message, or `: keepalive\n\n` on timeout (prevents proxy idle disconnects).
  4. Stops after emitting a terminal `order.status` event (`DELIVERED`/`CANCELLED`).
  5. `finally: event_hub.unsubscribe(oid, queue)` cleans up on disconnect, cancellation, or completion.
- **Response headers:** `Content-Type: text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`.

---

## 5. Single-Process Limitation & Multi-Instance Path

Because `OrderEventHub` stores subscriber queues in Python memory, **all publishers and SSE subscribers must share the same process** (`uvicorn --workers 1`). Scaling horizontally to multiple workers or instances would require replacing `OrderEventHub.publish`/`subscribe` with a shared broker such as Redis Pub/Sub.