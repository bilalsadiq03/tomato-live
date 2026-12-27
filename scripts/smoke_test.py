"""End-to-end local smoke test for a running Compose stack.

Run with: python scripts/smoke_test.py
Requires ENABLE_EVAL_ENDPOINTS=true and the documented local webhook secret.
"""
import concurrent.futures
import hashlib
import hmac
import json
import os
import time
import uuid

import httpx
from redis import Redis


BASE_URL = os.getenv("TOMATO_BASE_URL", "http://localhost:8000")
WEBHOOK_SECRET = os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test")
# Use a fresh, isolated GEO cell so previous smoke runs cannot receive this run's offer.
LAT = 35.0 + (time.time_ns() % 1_000_000) / 1_000_000
LNG = 85.0 + ((time.time_ns() // 7) % 1_000_000) / 1_000_000


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"PASS {message}")


def expect_status(response, status, label):
    check(response.status_code == status, f"{label}: HTTP {response.status_code}, expected {status}")


def pay(client, order, amount, event_id=None, signature_override=None):
    event = {"id": event_id or f"evt-{uuid.uuid4()}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": amount}}
    body = json.dumps(event, separators=(",", ":"))
    timestamp = str(int(time.time()))
    digest = hmac.new(WEBHOOK_SECRET.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    headers = {"X-Signature": signature_override or f"t={timestamp},v1={digest}"}
    return client.post("/api/payments/webhook", content=body, headers=headers)


def create_order(client, customer_token, restaurant_id, key=None):
    return client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer_token}", "Idempotency-Key": key or str(uuid.uuid4())},
        json={"restaurant_id": restaurant_id, "items": [{"name": "Smoke meal", "quantity": 2, "unit_price": "125.50"}]},
    )


def main():
    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        expect_status(client.get("/api/health"), 200, "health")
        expect_status(client.get("/openapi.json"), 200, "OpenAPI")

        actors_response = client.post("/api/eval/actors", json={"riders": 2, "restaurants": 2, "customers": 2, "near": {"lat": LAT, "lng": LNG}, "rider_capacity": 2})
        expect_status(actors_response, 200, "evaluation actor hook")
        actors = actors_response.json()
        rider, other_rider = actors["riders"]
        restaurant, other_restaurant = actors["restaurants"]
        customer, other_customer = actors["customers"]
        ch = {"Authorization": f"Bearer {customer['token']}"}
        rh = {"Authorization": f"Bearer {rider['token']}"}
        resth = {"Authorization": f"Bearer {restaurant['token']}"}

        email = f"smoke-{uuid.uuid4()}@example.com"
        registration = client.post("/auth/register", json={"email": email, "full_name": "Smoke Test", "password": "SmokeTest-password-123"})
        expect_status(registration, 201, "customer registration")
        login = client.post("/auth/login", json={"email": email, "password": "SmokeTest-password-123"})
        expect_status(login, 200, "customer login")
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"})
        expect_status(me, 200, "authenticated profile")

        key = str(uuid.uuid4())
        created = create_order(client, customer["token"], restaurant["id"], key)
        expect_status(created, 200, "order creation")
        order = created.json()
        check(order["status"] == "PLACED" and float(order["total"]) == 251.0, "order response status and total")
        duplicate = create_order(client, customer["token"], restaurant["id"], key)
        expect_status(duplicate, 200, "idempotent retry")
        check(duplicate.json()["id"] == order["id"], "idempotency returns the same order")
        mismatch = client.post("/api/orders", headers={**ch, "Idempotency-Key": key}, json={"restaurant_id": restaurant["id"], "items": [{"name": "Changed", "quantity": 1, "unit_price": "9.99"}]})
        expect_status(mismatch, 409, "idempotency payload mismatch")

        # Auth and ownership errors use the common error envelope.
        anonymous = client.get(f"/api/orders/{order['id']}")
        expect_status(anonymous, 401, "authentication required")
        forbidden = client.get(f"/api/orders/{order['id']}", headers={"Authorization": f"Bearer {other_customer['token']}"})
        expect_status(forbidden, 403, "customer ownership enforcement")
        wrong_restaurant = client.post(f"/api/orders/{order['id']}/status", headers={"Authorization": f"Bearer {other_restaurant['token']}"}, json={"status": "ACCEPTED"})
        expect_status(wrong_restaurant, 403, "restaurant ownership enforcement")

        bad_sig = pay(client, order, 25100, signature_override="t=1,v1=" + "0" * 64)
        expect_status(bad_sig, 401, "forged/stale payment signature rejection")
        bad_amount = pay(client, order, 25101)
        expect_status(bad_amount, 409, "payment amount validation")
        event_id = f"evt-{uuid.uuid4()}"
        paid = pay(client, order, 25100, event_id)
        expect_status(paid, 200, "signed payment webhook")
        replay = pay(client, order, 25100, event_id)
        expect_status(replay, 200, "payment replay response")
        check(replay.json()["duplicate"] is True, "payment event replay is idempotent")

        accepted = client.post(f"/api/orders/{order['id']}/status", headers=resth, json={"status": "ACCEPTED"})
        expect_status(accepted, 200, "restaurant accepts paid order")
        ready = client.post(f"/api/orders/{order['id']}/status", headers=resth, json={"status": "READY"})
        expect_status(ready, 200, "READY queues asynchronous dispatch")

        location = client.post(f"/api/riders/{rider['id']}/location", headers=rh, json={"lat": LAT, "lng": LNG})
        expect_status(location, 200, "rider location ingestion")
        client.post(f"/api/riders/{other_rider['id']}/location", headers={"Authorization": f"Bearer {other_rider['token']}"}, json={"lat": LAT + 0.02, "lng": LNG})
        nearby = client.get("/api/riders/nearby/search", params={"lat": LAT, "lng": LNG, "radius_km": 3}, headers=resth)
        expect_status(nearby, 200, "Redis GEO nearby search")

        offers = {"offers": []}
        offer_rider = None
        for _ in range(20):
            client.post(f"/api/riders/{rider['id']}/location", headers=rh, json={"lat": LAT, "lng": LNG})
            for candidate in (rider, other_rider):
                candidate_headers = {"Authorization": f"Bearer {candidate['token']}"}
                response = client.get(f"/api/riders/{candidate['id']}/offers", headers=candidate_headers)
                expect_status(response, 200, "rider offers endpoint")
                offers = response.json()
                if any(item["order_id"] == order["id"] for item in offers["offers"]):
                    offer_rider = candidate
                    break
            if offer_rider:
                break
            time.sleep(0.25)
        offer = next((item for item in offers["offers"] if item["order_id"] == order["id"]), None)
        check(offer is not None, "worker dispatches an offer to nearby rider")
        accepting_headers = {"Authorization": f"Bearer {offer_rider['token']}"}

        def accept_once():
            with httpx.Client(base_url=BASE_URL, timeout=10) as concurrent_client:
                return concurrent_client.post(f"/api/riders/{offer_rider['id']}/offers/{offer['offer_id']}/accept", headers=accepting_headers)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: accept_once(), range(2)))
        statuses = sorted(response.status_code for response in results)
        check(statuses == [200, 409], f"parallel accept race is serialized ({statuses})")

        tracked = client.get(f"/api/orders/{order['id']}", headers=ch)
        expect_status(tracked, 200, "customer reads assigned order")
        check(tracked.json()["rider_id"] == offer_rider["id"], "order has exactly one assigned rider")

        support = client.post("/api/support/ask", headers=ch, json={"order_id": order["id"], "question": "Where is my order?"})
        expect_status(support, 200, "grounded order support")
        check("READY" in support.json()["answer"], "support uses database order status")
        late = client.post("/api/support/ask", headers=ch, json={"order_id": order["id"], "question": "Why is my order late?"})
        expect_status(late, 200, "delay classification")
        check(bool(late.json()["order"]["delay_reason"]), "delay reason is persisted and returned")

        # SSE must promptly send a snapshot; closing the stream also checks that it opens.
        with client.stream("GET", f"/api/orders/{order['id']}/track", headers=ch, timeout=5) as stream:
            expect_status(stream, 200, "SSE tracking connection")
            first_line = next(stream.iter_lines())
            check("event: snapshot" in first_line, "SSE sends an initial snapshot")

        picked = client.post(f"/api/orders/{order['id']}/status", headers=accepting_headers, json={"status": "PICKED_UP"})
        expect_status(picked, 200, "rider pickup transition")
        delivered = client.post(f"/api/orders/{order['id']}/status", headers=accepting_headers, json={"status": "DELIVERED"})
        expect_status(delivered, 200, "rider delivery transition")
        illegal = client.post(f"/api/orders/{order['id']}/status", headers=resth, json={"status": "ACCEPTED"})
        expect_status(illegal, 409, "illegal state transition rejection")

        unpaid_order_response = create_order(client, customer["token"], restaurant["id"])
        expect_status(unpaid_order_response, 200, "second order for payment gate")
        unpaid = unpaid_order_response.json()
        payment_gate = client.post(f"/api/orders/{unpaid['id']}/status", headers=resth, json={"status": "ACCEPTED"})
        expect_status(payment_gate, 409, "unpaid order cannot be accepted")

        # Verify the 30-second offer deadline and reassignment to another rider.
        expiring_response = create_order(client, customer["token"], restaurant["id"])
        expect_status(expiring_response, 200, "offer-expiry test order")
        expiring_order = expiring_response.json()
        expect_status(pay(client, expiring_order, 25100), 200, "offer-expiry test payment")
        expect_status(client.post(f"/api/orders/{expiring_order['id']}/status", headers=resth, json={"status": "ACCEPTED"}), 200, "offer-expiry test acceptance")
        expect_status(client.post(f"/api/orders/{expiring_order['id']}/status", headers=resth, json={"status": "READY"}), 200, "offer-expiry test READY")
        first_offer = None
        first_offer_rider = None
        for _ in range(30):
            for candidate in (rider, other_rider):
                client.post(f"/api/riders/{candidate['id']}/location", headers={"Authorization": f"Bearer {candidate['token']}"}, json={"lat": LAT, "lng": LNG})
                response = client.get(f"/api/riders/{candidate['id']}/offers", headers={"Authorization": f"Bearer {candidate['token']}"})
                match = next((item for item in response.json()["offers"] if item["order_id"] == expiring_order["id"]), None)
                if match:
                    first_offer, first_offer_rider = match, candidate
                    break
            if first_offer:
                break
            time.sleep(0.25)
        check(first_offer is not None, "worker creates offer for expiry test")
        # Keep riders online while waiting so reassignment tests the offer deadline,
        # rather than the separate 60-second offline timeout.
        for _ in range(33):
            for candidate in (rider, other_rider):
                client.post(f"/api/riders/{candidate['id']}/location", headers={"Authorization": f"Bearer {candidate['token']}"}, json={"lat": LAT, "lng": LNG})
            time.sleep(1)
        expired_accept = client.post(f"/api/riders/{first_offer_rider['id']}/offers/{first_offer['offer_id']}/accept", headers={"Authorization": f"Bearer {first_offer_rider['token']}"})
        expect_status(expired_accept, 409, "offer acceptance after deadline")
        other_candidate = other_rider if first_offer_rider["id"] == rider["id"] else rider
        new_offers = client.get(f"/api/riders/{other_candidate['id']}/offers", headers={"Authorization": f"Bearer {other_candidate['token']}"}).json()["offers"]
        check(any(item["order_id"] == expiring_order["id"] for item in new_offers), "expired offer is reassigned to next rider")

        # Verify exact 60-second online cutoff directly against Redis heartbeat data.
        redis_client = Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
        redis_client.set(f"rider:last_seen:{rider['id']}", str(time.time() - 61), ex=120)
        nearby_after_offline = client.get("/api/riders/nearby/search", params={"lat": LAT, "lng": LNG, "radius_km": 3}, headers=resth).json()["riders"]
        check(all(item["rider_id"] != rider["id"] for item in nearby_after_offline), "rider with heartbeat older than 60 seconds is offline")
        redis_client.close()

    print("Smoke flow passed. High-volume load testing remains a separate benchmark.")


if __name__ == "__main__":
    main()
