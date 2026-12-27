import asyncio
import hashlib
import hmac
import json
import time
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.core.redis import create_redis_client
from app.main import app
from app.models.dispatch_offer import DispatchOffer
from app.models.order import Order
from app.services.dispatch_service import dispatch_order
from app.services.location_service import update_rider_location


def _sign_payment(order_id: str, amount_paise: int) -> tuple[bytes, str]:
    secret = get_settings().PAYMENT_WEBHOOK_SECRET
    payload = {
        "id": f"evt-{uuid.uuid4()}",
        "type": "payment.succeeded",
        "data": {"order_id": order_id, "amount": amount_paise},
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return raw, f"t={ts},v1={sig}"


@pytest.fixture
async def client():
    redis = create_redis_client()
    app.state.redis = redis
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
    await redis.aclose()


async def _seed_actors(client: httpx.AsyncClient, riders: int, lat: float, lng: float, capacity: int = 2):
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": lat, "lng": lng},
            "rider_capacity": capacity,
        },
    )
    assert resp.status_code == 200
    return resp.json()


async def _create_ready_order(client: httpx.AsyncClient, customer_token: str, restaurant_token: str, restaurant_id: str):
    order_resp = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": str(uuid.uuid4())},
        json={"restaurant_id": restaurant_id, "items": [{"name": "Race Meal", "quantity": 1, "unit_price": 100.0}]},
    )
    assert order_resp.status_code == 200
    order = order_resp.json()

    raw, sig = _sign_payment(order["id"], 10000)
    pay_resp = await client.post(
        "/api/payments/webhook",
        headers={"X-Signature": sig, "Content-Type": "application/json"},
        content=raw,
    )
    assert pay_resp.status_code == 200

    for status in ("ACCEPTED", "READY"):
        st_resp = await client.post(
            f"/api/orders/{order['id']}/status",
            headers={"Authorization": f"Bearer {restaurant_token}"},
            json={"status": status},
        )
        assert st_resp.status_code == 200

    return order


async def test_parallel_dispatch_creates_single_offer(client: httpx.AsyncClient):
    lat, lng = 21.1234, 79.1234
    actors = await _seed_actors(client, riders=2, lat=lat, lng=lng, capacity=2)
    for rider in actors["riders"]:
        await update_rider_location(app.state.redis, rider["id"], lat, lng)

    order = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )
    order_uuid = uuid.UUID(order["id"])

    async def _run_dispatch():
        async with AsyncSessionLocal() as db:
            return await dispatch_order(db=db, redis=app.state.redis, order_id=order_uuid)

    results = await asyncio.gather(*[_run_dispatch() for _ in range(5)])
    created = [r for r in results if r["status"] == "offer_created"]
    assert len(created) == 1

    async with AsyncSessionLocal() as db:
        count = (
            await db.execute(select(func.count(DispatchOffer.id)).where(DispatchOffer.order_id == order_uuid))
        ).scalar_one()
        assert count == 1


async def test_parallel_accept_race_prevents_double_assignment(client: httpx.AsyncClient):
    lat, lng = 22.2345, 78.2345
    actors = await _seed_actors(client, riders=1, lat=lat, lng=lng, capacity=2)
    rider = actors["riders"][0]
    await update_rider_location(app.state.redis, rider["id"], lat, lng)

    order = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )
    async with AsyncSessionLocal() as db:
        res = await dispatch_order(db=db, redis=app.state.redis, order_id=uuid.UUID(order["id"]))
    assert res["status"] == "offer_created"
    offer_id = res["offer_id"]

    async def _accept():
        return await client.post(
            f"/api/riders/{rider['id']}/offers/{offer_id}/accept",
            headers={"Authorization": f"Bearer {rider['token']}"},
        )

    responses = await asyncio.gather(*[_accept() for _ in range(5)])
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 409, 409, 409, 409]


async def test_capacity_enforced_under_concurrent_offers(client: httpx.AsyncClient):
    lat, lng = 23.3456, 77.3456
    actors = await _seed_actors(client, riders=1, lat=lat, lng=lng, capacity=1)
    rider = actors["riders"][0]
    await update_rider_location(app.state.redis, rider["id"], lat, lng)

    o1 = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )
    o2 = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )

    async with AsyncSessionLocal() as db:
        r1 = await dispatch_order(db=db, redis=app.state.redis, order_id=uuid.UUID(o1["id"]))
        r2 = await dispatch_order(db=db, redis=app.state.redis, order_id=uuid.UUID(o2["id"]))

    # Because capacity=1 reserves a slot for pending offers, the second dispatch cannot over-offer.
    assert r1["status"] == "offer_created"
    assert r2["status"] == "no_available_rider"

    accept = await client.post(
        f"/api/riders/{rider['id']}/offers/{r1['offer_id']}/accept",
        headers={"Authorization": f"Bearer {rider['token']}"},
    )
    assert accept.status_code == 200

    async with AsyncSessionLocal() as db:
        assigned_count = (
            await db.execute(
                select(func.count(Order.id)).where(
                    Order.rider_id == uuid.UUID(rider["id"]),
                    Order.status.in_(["READY", "PICKED_UP"]),
                )
            )
        ).scalar_one()
        assert assigned_count == 1


async def test_route_batching_prefers_compatible_rider(client: httpx.AsyncClient):
    lat, lng = 24.4567, 76.4567
    actors = await _seed_actors(client, riders=2, lat=lat, lng=lng, capacity=2)
    r_batched = actors["riders"][0]
    r_other = actors["riders"][1]

    # Put r_batched at 0.3 km away and r_other at 0.5 km away; r_batched gets order 1,
    # then order 2 from the same restaurant should batch onto r_batched.
    await update_rider_location(app.state.redis, r_batched["id"], lat + 0.002, lng)
    await update_rider_location(app.state.redis, r_other["id"], lat + 0.004, lng)

    o1 = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )
    async with AsyncSessionLocal() as db:
        d1 = await dispatch_order(db=db, redis=app.state.redis, order_id=uuid.UUID(o1["id"]))
    assert d1["status"] == "offer_created"
    assert d1["rider_id"] == r_batched["id"]

    acc = await client.post(
        f"/api/riders/{r_batched['id']}/offers/{d1['offer_id']}/accept",
        headers={"Authorization": f"Bearer {r_batched['token']}"},
    )
    assert acc.status_code == 200

    o2 = await _create_ready_order(
        client, actors["customers"][0]["token"], actors["restaurants"][0]["token"], actors["restaurants"][0]["id"]
    )
    async with AsyncSessionLocal() as db:
        d2 = await dispatch_order(db=db, redis=app.state.redis, order_id=uuid.UUID(o2["id"]))
    assert d2["status"] == "offer_created"
    assert d2["rider_id"] == r_batched["id"]
    assert d2["batched"] is True


async def test_rate_limiting_returns_429(client: httpx.AsyncClient, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_REQUESTS", 3)
    monkeypatch.setattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60)

    # Clear existing ratelimit keys for testclient IP.
    keys = await app.state.redis.keys("ratelimit:*")
    if keys:
        await app.state.redis.delete(*keys)

    statuses = []
    for _ in range(4):
        resp = await client.get("/auth/me")
        statuses.append(resp.status_code)

    assert statuses[:3] == [401, 401, 401]
    assert statuses[3] == 429
