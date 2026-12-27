# Tomato Live — Concurrency and Dispatch Internals

This document details the exact concurrency-safety mechanisms in [apps/dispatch/services.py](../apps/dispatch/services.py), [apps/dispatch/worker.py](../apps/dispatch/worker.py), [apps/dispatch/models.py](../apps/dispatch/models.py), and [apps/orders/state_machine.py](../apps/orders/state_machine.py).

---

## 1. Why Dispatch Is Asynchronous

Marking an order `READY` must **never** perform rider search or offer creation inside the HTTP request. Instead, `transition_order_status` inserts a `DispatchJob(job_type="DISPATCH_ORDER", run_at=now)` inside the **exact same `transaction.atomic()`** that updates `Order.status = "READY"`.

- **Durability:** If the process crashes or Redis blips right after commit, the job still exists in PostgreSQL.
- **Latency:** The HTTP response returns immediately without waiting on Redis `GEOSEARCH`, rider lock contention, or offer creation.
- **Low idle wake latency:** `transaction.on_commit(notify_worker)` sets an in-process `threading.Event`, waking the background worker thread immediately without waiting for the `0.5s` poll interval. The same immediate wake is also registered on commit when `reject_offer` or a late-expired `accept_offer` enqueues a reassignment job.

---

## 2. PostgreSQL-Backed `DispatchJob` Queue & Lease Claiming

`process_one_job()` ([apps/dispatch/worker.py](../apps/dispatch/worker.py)) claims a single due job atomically:

```python
job = (
    DispatchJob.objects.select_for_update(skip_locked=True)
    .filter(
        Q(status=JobStatus.PENDING, run_at__lte=now)
        | Q(status=JobStatus.RUNNING, locked_at__lte=lease_cutoff)
    )
    .order_by("run_at", "created_at")
    .first()
)
```

1. `SELECT ... FOR UPDATE SKIP LOCKED` ensures multiple concurrent workers never block on or double-claim the same job.
2. When claimed, the worker stamps:
   - `status = JobStatus.RUNNING`
   - `attempts += 1`
   - `locked_at = now`
   - `locked_by = worker_id` (`worker-<pid>-<8-hex>`)
3. **Lease protection:** A healthy worker actively processing a job within `DISPATCH_JOB_LEASE_SECONDS` (`60s`) cannot have its job reclaimed by another worker.
4. **Fencing token:** Completion and failure updates filter by `DispatchJob.objects.filter(id=job.id, locked_by=wid)`. If a slow/stalled worker wakes up after its lease expired and another worker reclaimed the job, the old worker cannot overwrite the newer worker's state.
5. **Failure retry:** On exception, if `attempts >= max_attempts` (`20`), the job transitions to `FAILED`; otherwise it returns to `PENDING` with `run_at = now + 2s` and records `last_error`.

---

## 3. Stale `RUNNING` Job Recovery & Worker Crashes

`recover_stale_jobs(lease_seconds=None)` runs:
- **Once on worker startup** (`run_worker_loop`).
- **Periodically every `DISPATCH_JOB_REAPER_INTERVAL_SECONDS` (`15s`)** inside the loop.

It selects (`FOR UPDATE SKIP LOCKED`):
- `status=RUNNING AND locked_at <= now - lease_seconds`
- Legacy safety: `status=RUNNING AND locked_at IS NULL AND updated_at <= now - lease_seconds`

Recovered jobs are reset to `PENDING` (with `locked_at=None`, `locked_by=""`, `run_at=now`) or marked `FAILED` if `attempts >= max_attempts`.

---

## 4. Nearest-Rider Selection and Pending-Offer Capacity Reservations

In `create_next_offer_for_order(order_id)` ([apps/dispatch/services.py](../apps/dispatch/services.py)):

1. Locks `Order` (`select_for_update(of=("self",))`) and verifies `status == READY` and `assigned_rider_id is None`.
2. Lazily expires any overdue `PENDING` offers for this order via `release_pending_offers_for_order(..., new_status=EXPIRED, only_expired=True)`, decrementing those riders' `reserved_orders_count`.
3. If an unexpired `PENDING` offer already exists for this order, returns `None` (never sends two simultaneous offers for one order).
4. Excludes all riders who already have *any* `DispatchOffer` row for this order (matching the unique `(order, rider)` constraint).
5. Iterates `DISPATCH_RADIUS_STEPS_KM` (`3.0, 6.0, 12.0, 25.0` km), calling Redis `find_nearest_online_riders(..., limit=50, exclude_ids=already_offered_ids)`.
6. Locks available candidates in PostgreSQL with:
   ```python
   Rider.objects.select_for_update(skip_locked=True).filter(
       id__in=candidate_ids,
       active_orders_count__lt=F("capacity") - F("reserved_orders_count"),
   )
   ```
   Using `skip_locked=True` prevents two concurrent dispatch workers from blocking on the same rider when many orders become `READY` simultaneously.
7. Picks the closest available candidate, atomically increments `chosen_rider.reserved_orders_count += 1`, inserts `DispatchOffer(status=PENDING, expires_at=now+30s)`, and inserts `DispatchJob(EXPIRE_OFFER, run_at=expires_at)`.
8. If no rider is free in any radius step:
   - Checks retry caps: **`MAX_DISPATCH_ATTEMPTS = 10`** or **`MAX_DISPATCH_AGE_SECONDS = 600`** (`10 minutes` after `ready_at` / `created_at`). Once either cap is reached, logs a warning and stops scheduling retries.
   - Otherwise inserts a retry `DispatchJob(DISPATCH_ORDER)` using exponential backoff `_RETRY_BACKOFF_MULTIPLIERS = (1, 1, 2, 2, 4, 6, 12)` multiplied by `DISPATCH_RETRY_BACKOFF_SECONDS` (default `5s`), capped at `max(60, base)` seconds (`5, 5, 10, 10, 20, 30, 60, 60, 60` = **`260s`** total across retries before attempt 10 stops).

### Interaction of `active_orders_count` and `reserved_orders_count`

| Event | `reserved_orders_count` | `active_orders_count` | Net (`active + reserved`) |
| :--- | :--- | :--- | :--- |
| Offer created (`PENDING`) | `+1` | unchanged | `+1` (must be `≤ capacity`) |
| Offer accepted (`ACCEPTED`) | `-1` | `+1` | unchanged |
| Offer expired (`EXPIRED`) | `-1` | unchanged | `-1` |
| Offer rejected (`REJECTED`) | `-1` | unchanged | `-1` |
| Offer cancelled (`CANCELLED`) | `-1` | unchanged | `-1` |
| Assigned order `DELIVERED`/`CANCELLED` | unchanged | `-1` | `-1` |

---

## 5. Database Invariants

1. **`dispatch_offers.one_accepted_offer_per_order`** — partial unique constraint on `(order)` `WHERE status = 'ACCEPTED'`. Guarantees at most one rider can ever win an order.
2. **`dispatch_offers.one_offer_per_order_rider`** — unique constraint on `(order, rider)`. Prevents duplicate offers to the same rider for the same order.
3. **`riders.rider_capacity_gte_1`** — `CHECK (capacity >= 1)`.
4. **`riders.rider_active_orders_gte_0`** — `CHECK (active_orders_count >= 0)`.
5. **`riders.rider_reserved_orders_gte_0`** — `CHECK (reserved_orders_count >= 0)`.
6. **`riders.rider_active_orders_lte_capacity`** — `CHECK (active_orders_count <= capacity)`.
7. **`riders.rider_active_plus_reserved_lte_capacity`** — `CHECK (active_orders_count <= capacity - reserved_orders_count)`.

---

## 6. Deadlock Prevention & Global Lock Ordering

Every mutating path in dispatch acquires row locks in the **exact same canonical order**:

```
Order  →  Rider (ascending UUID if multiple)  →  DispatchOffer
```

- `accept_offer`: reads `offer_ref` (`id`, `order_id`, `rider_id`) unlocked first, then locks `Order` → `Rider` → `DispatchOffer`.
- `expire_offer`: reads `offer_ref` unlocked first, then locks `Order` → `Rider` → `DispatchOffer`.
- `reject_offer`: reads `offer_ref` unlocked first, then locks `Order` → `Rider` → `DispatchOffer`.
- `release_pending_offers_for_order`: assumes caller holds `Order` lock, locks riders via `.order_by("id")`, then locks pending `DispatchOffer` rows.
- `create_next_offer_for_order`: locks `Order` (`of=("self",)`), then `Rider` (`skip_locked=True`), then inserts `DispatchOffer`.

### Deferred Exception Pattern on Late/Expired Accept
In `accept_offer`, if an offer is discovered to be expired (`expires_at <= now`), the order is no longer `READY`, or the order is already assigned:
- The service updates the offer status (`EXPIRED`/`CANCELLED`), decrements `rider.reserved_orders_count`, and (when expired on an unassigned `READY` order) inserts a new `DISPATCH_ORDER` job and schedules `transaction.on_commit(notify_worker)`.
- It stores the `AppAPIError` in `deferred_error` and raises it **after** exiting `with transaction.atomic():`. This ensures PostgreSQL **commits** the cleanup, reservation release, and reassignment job (and wakes the worker on commit) instead of rolling it back on exception.

---

## 7. Worker Lifecycle (Startup and Shutdown)

- **Integrated mode (default, `DISPATCH_WORKER_AUTOSTART=true`):**
  - Started in `config/asgi.py` during `lifespan.startup` via `start_worker_thread()`, which is idempotent (`_worker_lock` + `is_alive()` guard).
  - Runs as daemon thread `tomato-dispatch-worker`, calling `close_old_connections()` before and after every loop iteration.
  - Stopped gracefully in `lifespan.shutdown` via `stop_worker_thread(timeout=5.0)`, which sets `_stop_event` and `_wake_event` and joins the thread.
- **Standalone mode:** `python manage.py run_dispatcher` ([run_dispatcher.py](../apps/dispatch/management/commands/run_dispatcher.py)) handles `SIGINT`/`SIGTERM` and runs the exact same `run_worker_loop`. Set `DISPATCH_WORKER_AUTOSTART=false` on web processes if running standalone.