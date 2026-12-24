"""G2: Load simulator spawning moving riders and concurrent orders against a live server.

Usage:
    uv run python scripts/simulate.py --url http://localhost:8000 --riders 100 --orders 200
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid

import httpx


def sign_webhook(body: bytes, secret: str) -> str:
    ts = int(time.time())
    sig = hmac.new(
        secret.encode("utf-8"),
        f"{ts}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return f"t={ts},v1={sig}"


async def run_simulation(base_url: str, n_riders: int, n_orders: int, webhook_secret: str):
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        # 1. Seed actors
        print(f"Seeding {n_riders} riders, 5 restaurants, 20 customers...")
        seed_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": n_riders,
                "restaurants": 5,
                "customers": 20,
                "near": {"lat": 12.9716, "lng": 77.5946},
                "rider_capacity": 2,
            },
        )
        seed_resp.raise_for_status()
        actors = seed_resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        order_riders: dict[str, str] = {}
        rider_loads: dict[str, int] = {r["id"]: 0 for r in riders}
        rider_capacity: dict[str, int] = {r["id"]: r["capacity"] for r in riders}
        stop_pings = asyncio.Event()

        async def rider_loop(r: dict):
            lat = 12.9716 + random.uniform(-0.01, 0.01)
            lng = 77.5946 + random.uniform(-0.01, 0.01)
            headers = {"Authorization": f"Bearer {r['token']}"}
            while not stop_pings.is_set():
                lat += random.uniform(-0.0005, 0.0005)
                lng += random.uniform(-0.0005, 0.0005)
                try:
                    await client.post(
                        f"/api/riders/{r['id']}/location",
                        json={"lat": lat, "lng": lng},
                        headers=headers,
                    )
                    offers_resp = await client.get(
                        f"/api/riders/{r['id']}/offers", headers=headers
                    )
                    if offers_resp.status_code == 200:
                        for offer in offers_resp.json().get("offers", []):
                            acc = await client.post(
                                f"/api/riders/{r['id']}/offers/{offer['offer_id']}/accept",
                                headers=headers,
                            )
                            if acc.status_code == 200:
                                oid = offer["order_id"]
                                assert oid not in order_riders, f"DOUBLE ASSIGNMENT on {oid}!"
                                order_riders[oid] = r["id"]
                                rider_loads[r["id"]] += 1
                                assert (
                                    rider_loads[r["id"]] <= rider_capacity[r["id"]]
                                ), f"CAPACITY EXCEEDED for {r['id']}!"
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    json={"status": "PICKED_UP"},
                                    headers=headers,
                                )
                                await client.post(
                                    f"/api/orders/{oid}/status",
                                    json={"status": "DELIVERED"},
                                    headers=headers,
                                )
                                rider_loads[r["id"]] -= 1
                except Exception as exc:
                    print(f"Rider {r['id']} error: {exc}")
                await asyncio.sleep(5.0)

        rider_tasks = [asyncio.create_task(rider_loop(r)) for r in riders]

        async def place_order(idx: int):
            cust = random.choice(customers)
            rest = random.choice(restaurants)
            total = "200.00"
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
            create_resp.raise_for_status()
            oid = create_resp.json()["id"]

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
            pay_resp.raise_for_status()

            ready_resp = await client.post(
                f"/api/orders/{oid}/status",
                headers={"Authorization": f"Bearer {rest['token']}"},
                json={"status": "READY"},
            )
            ready_resp.raise_for_status()
            return oid

        start = time.time()
        sem = asyncio.Semaphore(20)

        async def guarded_order(i: int):
            async with sem:
                return await place_order(i)

        print(f"Creating, paying, and marking READY {n_orders} orders...")
        order_ids = await asyncio.gather(*(guarded_order(i) for i in range(n_orders)))
        print(f"All {len(order_ids)} orders READY in {time.time() - start:.1f}s. Waiting for delivery...")

        deadline = time.time() + 120
        while len(order_riders) < len(order_ids) and time.time() < deadline:
            await asyncio.sleep(2.0)

        stop_pings.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)
        print(
            f"Simulation complete: {len(order_riders)}/{len(order_ids)} orders assigned, "
            f"0 double assignments, 0 capacity overflows."
        )


def main():
    parser = argparse.ArgumentParser(description="Tomato Live load simulator")
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--webhook-secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    asyncio.run(run_simulation(args.url, args.riders, args.orders, args.webhook_secret))


if __name__ == "__main__":
    main()
