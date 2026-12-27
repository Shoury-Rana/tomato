"""G2: Load simulator spawning moving riders and concurrent orders against a live server.

Matches the automated hooks and checklist in docs/problem_statement.md:
- POST /api/eval/actors
- POST /api/orders (Idempotency-Key; verifies id, status, total)
- POST /api/payments/webhook (X-Signature: t=...,v1=...)
- POST /api/orders/:id/status -> READY (verifies async dispatch: assigned_rider_id=None)
- POST /api/riders/:id/location every 5s
- GET  /api/riders/:id/offers (verifies {offer_id, order_id})
- POST /api/riders/:id/offers/:offerId/accept -> PICKED_UP -> DELIVERED

Usage:
    uv run python scripts/simulate.py --url http://127.0.0.1:8000 --riders 100 --orders 200
    uv run python scripts/simulate.py --url http://127.0.0.1:8000 --riders 100 --orders 300 --deadline 120
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import sys
import time
import uuid
from collections import defaultdict

import httpx


def sign_webhook(body: bytes, secret: str) -> str:
    ts = int(time.time())
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def run_simulation(
    base_url: str,
    n_riders: int,
    n_orders: int,
    webhook_secret: str,
    rider_capacity: int = 2,
    deadline_s: int = 120,
    ping_interval: float = 5.0,
    poll_interval: float = 2.0,
) -> int:
    max_conn = max(150, n_riders + 50)
    limits = httpx.Limits(max_connections=max_conn, max_keepalive_connections=max_conn)
    timeout = httpx.Timeout(connect=15.0, read=30.0, write=15.0, pool=15.0)

    async with httpx.AsyncClient(base_url=base_url, limits=limits, timeout=timeout) as client:
        n_rest = max(5, min(20, n_riders // 10))
        n_cust = max(10, min(50, n_riders // 3))
        print(f"Seeding {n_riders} riders (cap={rider_capacity}), {n_rest} restaurants, {n_cust} customers...")

        seed_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": n_riders,
                "restaurants": n_rest,
                "customers": n_cust,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": rider_capacity,
            },
            timeout=90.0,
        )
        seed_resp.raise_for_status()
        actors = seed_resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        order_riders: dict[str, str] = {}
        rider_loads: dict[str, int] = {r["id"]: 0 for r in riders}
        rider_cap: dict[str, int] = {r["id"]: r["capacity"] for r in riders}
        pending_delivery: dict[str, list[tuple[str, str]]] = defaultdict(list)
        delivered_orders: set[str] = set()
        double_assignments: list[str] = []
        capacity_violations: list[str] = []
        contract_errors: list[str] = []
        http_errors = 0
        stop_event = asyncio.Event()

        async def ping_loop(r: dict) -> None:
            nonlocal http_errors
            lat = 12.9716 + random.uniform(-0.01, 0.01)
            lng = 77.5946 + random.uniform(-0.01, 0.01)
            headers = {"Authorization": f"Bearer {r['token']}"}
            await asyncio.sleep(random.uniform(0.0, min(ping_interval, 2.0)))
            while not stop_event.is_set():
                lat += random.uniform(-0.0005, 0.0005)
                lng += random.uniform(-0.0005, 0.0005)
                try:
                    resp = await client.post(
                        f"/api/riders/{r['id']}/location",
                        json={"lat": lat, "lng": lng},
                        headers=headers,
                    )
                    if resp.status_code != 200:
                        http_errors += 1
                except Exception:
                    http_errors += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=ping_interval)
                except asyncio.TimeoutError:
                    pass

        async def offer_and_delivery_loop(r: dict) -> None:
            nonlocal http_errors
            rid = r["id"]
            headers = {"Authorization": f"Bearer {r['token']}"}
            await asyncio.sleep(random.uniform(0.0, min(poll_interval, 1.5)))
            while not stop_event.is_set():
                if pending_delivery[rid]:
                    next_pending: list[tuple[str, str]] = []
                    for oid, stage in list(pending_delivery[rid]):
                        cur = stage
                        try:
                            if cur == "ACCEPTED":
                                pu = await client.post(
                                    f"/api/orders/{oid}/status",
                                    json={"status": "PICKED_UP"},
                                    headers=headers,
                                )
                                if pu.status_code == 200:
                                    cur = "PICKED_UP"
                                else:
                                    http_errors += 1
                            if cur == "PICKED_UP":
                                dl = await client.post(
                                    f"/api/orders/{oid}/status",
                                    json={"status": "DELIVERED"},
                                    headers=headers,
                                )
                                if dl.status_code == 200:
                                    delivered_orders.add(oid)
                                    rider_loads[rid] = max(0, rider_loads[rid] - 1)
                                    continue
                                http_errors += 1
                        except Exception:
                            http_errors += 1
                        next_pending.append((oid, cur))
                    pending_delivery[rid] = next_pending

                try:
                    offers_resp = await client.get(
                        f"/api/riders/{rid}/offers", headers=headers
                    )
                    if offers_resp.status_code != 200:
                        http_errors += 1
                    else:
                        for offer in offers_resp.json().get("offers", []):
                            if set(offer.keys()) != {"offer_id", "order_id"}:
                                contract_errors.append(f"Unexpected offer keys: {list(offer.keys())}")
                            acc = await client.post(
                                f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",
                                headers=headers,
                            )
                            if acc.status_code == 200:
                                oid = offer["order_id"]
                                if oid in order_riders and order_riders[oid] != rid:
                                    double_assignments.append(oid)
                                else:
                                    order_riders[oid] = rid
                                rider_loads[rid] += 1
                                if rider_loads[rid] > rider_cap[rid]:
                                    capacity_violations.append(
                                        f"{rid}:{rider_loads[rid]}>{rider_cap[rid]}"
                                    )
                                pending_delivery[rid].append((oid, "ACCEPTED"))
                            elif acc.status_code != 409:
                                http_errors += 1
                except Exception:
                    http_errors += 1

                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    pass

        bg_tasks = [asyncio.create_task(ping_loop(r)) for r in riders]
        bg_tasks.extend(asyncio.create_task(offer_and_delivery_loop(r)) for r in riders)

        sem = asyncio.Semaphore(25)
        order_ids: list[str] = []

        async def place_order(idx: int) -> None:
            nonlocal http_errors
            async with sem:
                cust = random.choice(customers)
                rest = random.choice(restaurants)
                total = "200.00"
                try:
                    create_resp = await client.post(
                        "/api/orders",
                        headers={
                            "Authorization": f"Bearer {cust['token']}",
                            "Idempotency-Key": f"sim-{uuid.uuid4()}",
                        },
                        json={
                            "restaurant_id": rest["id"],
                            "items": [{"name": f"Combo {idx}", "qty": 1, "price": total}],
                            "total": total,
                            "delivery_lat": 12.9716 + random.uniform(-0.02, 0.02),
                            "delivery_lng": 77.5946 + random.uniform(-0.02, 0.02),
                        },
                    )
                    if create_resp.status_code != 201:
                        http_errors += 1
                        return
                    odata = create_resp.json()
                    if not all(k in odata for k in ("id", "status", "total")):
                        contract_errors.append(f"Order JSON missing keys: {list(odata.keys())}")
                        return
                    oid = odata["id"]

                    webhook_body = json.dumps(
                        {
                            "id": f"evt_sim_{uuid.uuid4()}",
                            "type": "payment.succeeded",
                            "data": {"order_id": oid, "amount": total},
                        }
                    ).encode("utf-8")
                    pay_resp = await client.post(
                        "/api/payments/webhook",
                        content=webhook_body,
                        headers={
                            "Content-Type": "application/json",
                            "X-Signature": sign_webhook(webhook_body, webhook_secret),
                        },
                    )
                    if pay_resp.status_code != 200 or pay_resp.json().get("order_status") != "ACCEPTED":
                        http_errors += 1
                        return

                    ready_resp = await client.post(
                        f"/api/orders/{oid}/status",
                        headers={"Authorization": f"Bearer {rest['token']}"},
                        json={"status": "READY"},
                    )
                    if ready_resp.status_code != 200:
                        http_errors += 1
                        return
                    if ready_resp.json().get("assigned_rider_id") is not None:
                        contract_errors.append(f"Order {oid} assigned synchronously on READY!")
                    order_ids.append(oid)
                except Exception:
                    http_errors += 1

        t_start = time.perf_counter()
        print(f"Creating, paying, and marking READY {n_orders} orders...")
        await asyncio.gather(*(place_order(i) for i in range(n_orders)))
        print(
            f"Submitted {len(order_ids)}/{n_orders} READY orders in "
            f"{time.perf_counter() - t_start:.1f}s. Waiting up to {deadline_s}s total..."
        )

        while (
            len(delivered_orders) < len(order_ids)
            and (time.perf_counter() - t_start) < deadline_s
        ):
            await asyncio.sleep(1.0)

        elapsed = time.perf_counter() - t_start
        stop_event.set()
        await asyncio.gather(*bg_tasks, return_exceptions=True)

        print(
            f"Simulation complete in {elapsed:.1f}s: "
            f"ready={len(order_ids)}/{n_orders}, assigned={len(order_riders)}, "
            f"delivered={len(delivered_orders)}/{n_orders}, "
            f"double_assignments={len(double_assignments)}, "
            f"capacity_violations={len(capacity_violations)}, "
            f"http_errors={http_errors}, contract_errors={len(contract_errors)}"
        )
        if contract_errors:
            print("Contract errors sample:", contract_errors[:5])

        ok = (
            len(order_ids) == n_orders
            and len(delivered_orders) == n_orders
            and len(double_assignments) == 0
            and len(capacity_violations) == 0
            and len(contract_errors) == 0
            and http_errors == 0
        )
        return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live load simulator")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--capacity", type=int, default=2)
    parser.add_argument("--deadline", type=int, default=120)
    parser.add_argument("--ping-interval", type=float, default=5.0)
    parser.add_argument("--poll-interval", type=float, default=2.0)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    code = asyncio.run(
        run_simulation(
            base_url=args.url,
            n_riders=args.riders,
            n_orders=args.orders,
            webhook_secret=args.webhook_secret,
            rider_capacity=args.capacity,
            deadline_s=args.deadline,
            ping_interval=args.ping_interval,
            poll_interval=args.poll_interval,
        )
    )
    sys.exit(code)


if __name__ == "__main__":
    main()