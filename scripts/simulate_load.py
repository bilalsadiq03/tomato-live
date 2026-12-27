"""High-volume load simulator: 200 orders and 100 moving riders.

Run with:
    python scripts/simulate_load.py

Requires a running API + dispatch worker with ENABLE_EVAL_ENDPOINTS=true
and PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test (or matching env vars).
"""
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import uuid

import httpx


BASE_URL = os.getenv("TOMATO_BASE_URL", "http://127.0.0.1:8000")
WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
NUM_RIDERS = int(os.getenv("SIM_RIDERS", "100"))
NUM_ORDERS = int(os.getenv("SIM_ORDERS", "200"))
RIDER_CAPACITY = 2
CENTER_LAT = 12.9716
CENTER_LNG = 77.5946


def sign_payment(order_id: str, amount_paise: int) -> tuple[bytes, dict]:
    event = {
        "id": f"evt-{uuid.uuid4()}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount_paise},
    }
    body = json.dumps(event, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"X-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"}


async def create_and_ready_order(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    customer: dict,
    restaurant: dict,
) -> str:
    async with sem:
        order_resp = await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": str(uuid.uuid4())},
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "Sim Combo", "quantity": 1, "unit_price": 150.0}],
            },
        )
        order_resp.raise_for_status()
        order = order_resp.json()

        body, headers = sign_payment(order["id"], 15000)
        pay_resp = await client.post("/api/payments/webhook", headers=headers, content=body)
        pay_resp.raise_for_status()

        for status in ("ACCEPTED", "READY"):
            st = await client.post(
                f"/api/orders/{order['id']}/status",
                headers={"Authorization": f"Bearer {restaurant['token']}"},
                json={"status": status},
            )
            st.raise_for_status()

        return order["id"]


async def rider_loop(
    client: httpx.AsyncClient,
    rider: dict,
    stop_event: asyncio.Event,
    rider_assignments: dict[str, set[str]],
    order_assignments: dict[str, list[str]],
):
    lat = CENTER_LAT + random.uniform(-0.015, 0.015)
    lng = CENTER_LNG + random.uniform(-0.015, 0.015)
    headers = {"Authorization": f"Bearer {rider['token']}"}

    while not stop_event.is_set():
        lat += random.uniform(-0.0005, 0.0005)
        lng += random.uniform(-0.0005, 0.0005)
        try:
            await client.post(f"/api/riders/{rider['id']}/location", headers=headers, json={"lat": lat, "lng": lng})
            offers_resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=headers)
            if offers_resp.status_code == 200:
                for offer in offers_resp.json().get("offers", []):
                    acc = await client.post(
                        f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    if acc.status_code == 200:
                        rider_assignments[rider["id"]].add(offer["order_id"])
                        order_assignments.setdefault(offer["order_id"], []).append(rider["id"])
        except httpx.HTTPError:
            pass
        await asyncio.sleep(1.0)


async def main():
    started = time.perf_counter()
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0, limits=limits) as client:
        actors_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": NUM_RIDERS,
                "restaurants": 10,
                "customers": 20,
                "near": {"lat": CENTER_LAT, "lng": CENTER_LNG},
                "rider_capacity": RIDER_CAPACITY,
            },
        )
        actors_resp.raise_for_status()
        actors = actors_resp.json()
        riders = actors["riders"]
        restaurants = actors["restaurants"]
        customers = actors["customers"]

        print(f"Seeded {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers")

        rider_assignments: dict[str, set[str]] = {r["id"]: set() for r in riders}
        order_assignments: dict[str, list[str]] = {}
        stop_event = asyncio.Event()

        rider_tasks = [
            asyncio.create_task(rider_loop(client, r, stop_event, rider_assignments, order_assignments))
            for r in riders
        ]

        # Give riders one initial ping cycle before flooding orders.
        await asyncio.sleep(1.5)

        sem = asyncio.Semaphore(25)
        order_ids = await asyncio.gather(
            *[
                create_and_ready_order(
                    client,
                    sem,
                    customers[i % len(customers)],
                    restaurants[i % len(restaurants)],
                )
                for i in range(NUM_ORDERS)
            ]
        )
        print(f"Created and marked READY: {len(order_ids)} orders in {time.perf_counter() - started:.2f}s")

        # Wait up to 60s for dispatch worker + riders to assign orders.
        deadline = time.perf_counter() + 60.0
        while time.perf_counter() < deadline:
            if len(order_assignments) >= len(order_ids):
                break
            await asyncio.sleep(1.0)

        stop_event.set()
        await asyncio.gather(*rider_tasks, return_exceptions=True)

    elapsed = time.perf_counter() - started
    double_assigned = {oid: rids for oid, rids in order_assignments.items() if len(rids) > 1}
    over_capacity = {rid: len(oids) for rid, oids in rider_assignments.items() if len(oids) > RIDER_CAPACITY}

    print(f"Simulation finished in {elapsed:.2f}s")
    print(f"Orders assigned: {len(order_assignments)}/{len(order_ids)}")
    print(f"Double assignments: {len(double_assigned)}")
    print(f"Over-capacity riders: {len(over_capacity)}")

    assert not double_assigned, f"Double assignment detected: {double_assigned}"
    assert not over_capacity, f"Capacity exceeded: {over_capacity}"
    assert len(order_assignments) >= int(NUM_ORDERS * 0.9), (
        f"Expected >= 90% orders assigned, got {len(order_assignments)}/{NUM_ORDERS}"
    )
    print("PASS: High-volume simulation verified zero double assignments and zero capacity violations.")


if __name__ == "__main__":
    asyncio.run(main())
