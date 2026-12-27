# Tomato Live — Architecture

Tomato Live is an asynchronous order-dispatch and real-time tracking backend built with **FastAPI**, **PostgreSQL**, and **Redis**.

---

## 1. System Components

```text
Clients (Customer / Restaurant / Rider / Payment Webhook)
   │
   ▼
FastAPI API (`app.main:app`)
   ├── Auth & RBAC (`PyJWT` + Argon2)
   ├── Rate Limiter (`app.core.rate_limit` -> Redis fixed-window)
   ├── Order & State Machine (`POST /api/orders`, `Idempotency-Key`)
   ├── Payment Webhook (`HMAC-SHA256` + `payment_events` unique constraint)
   ├── Rider Location & Offers (`Redis GEO` + `POST .../accept`)
   ├── SSE Gateway (`GET /api/orders/{id}/track` -> Redis Pub/Sub)
   └── Grounded Support (`POST /api/support/ask` -> DB & Redis tools)
   │
   ├──────────────► PostgreSQL 16 (source of truth, row-level locks)
   │
   └──────────────► Redis 7 (GEO, `dispatch:orders` queue, Pub/Sub, rate limits)
                       ▲
                       │ BLPOP / RPUSH
                       ▼
           Dispatch Worker (`app.workers.dispatch_worker`)
             ├── Queue consumer (`dispatch_order`)
             ├── 30s offer expiry & requeue (`expire_pending_offers`)
             └── Periodic recovery sweep (`recover_ready_orders`)
```

---

## 2. Concurrency & Double-Assignment Prevention

1. **Decoupled Async Queue**: Transitioning an order to `READY` commits to PostgreSQL and pushes `order_id` onto Redis (`dispatch:orders`). Dispatch never runs inside the HTTP request.
2. **Idempotent Dispatch (`dispatch_order`)**:
   - Acquires `SELECT ... FOR UPDATE` on the `Order` row.
   - Verifies `payment_status == "PAID"`, `status == "READY"`, `rider_id is None`, and no active `PENDING` offer exists.
   - Locks candidate `Rider` rows (`SELECT ... FOR UPDATE`) and checks `active_orders + active_pending_offers < rider.capacity` before creating a 30-second `DispatchOffer`.
3. **Serialized Offer Acceptance (`POST /api/riders/{id}/offers/{offerId}/accept`)**:
   - Acquires row locks in a consistent order: **`Order` → `Rider` → `DispatchOffer`** (`with_for_update()`), preventing deadlocks and racing acceptances.
   - Revalidates `offer.status == "PENDING"`, `offer.expires_at > now`, `order.rider_id is None`, and `active_orders < rider.capacity` inside the same database transaction.
   - Competing requests block on the row lock and receive `HTTP 409`.

---

## 3. Expired Offer Handling

- **On-read / On-accept**: If a rider attempts to accept after the 30-second `expires_at` deadline—even before the worker's expiry sweep runs—the accept endpoint marks the offer `EXPIRED`, commits, and returns `HTTP 409`.
- **Background Sweep**: `expire_pending_offers` uses `SELECT ... FOR UPDATE SKIP LOCKED` to mark expired `PENDING` offers as `EXPIRED` and requeues the `order_id` to `dispatch:orders` so the next eligible rider receives an offer.

---

## 4. High-Frequency Rider Location Scaling

- **Redis GEO (`riders:locations`)**: Each 5-second ping executes `GEOADD` ($O(\log N)$) and updates `rider:last_seen:{rider_id}` with a 120s TTL, avoiding high-frequency PostgreSQL writes on the hot path.
- **60-Second Offline Detection**: `find_nearby_riders` (`GEOSEARCH` sorted by distance) and `get_rider_location` discard any rider whose `last_seen` timestamp is $\ge 60$ seconds old.
- **Live SSE Fanout**: Location updates publish to `rider:{rider_id}:location`. Connected SSE clients (`GET /api/orders/{id}/track`) subscribe to `order:{id}:events` and dynamically subscribe to `rider:{rider_id}:location` on assignment, computing an updated `eta_minutes` using Haversine distance.

---

## 5. Dispatch Optimizations & Security

- **Route Batching**: Candidates with `capacity >= 2` and 1 active order at the same or a nearby restaurant ($\le 1.5\text{ km}$) receive a distance score bonus when within $2.0\text{ km}$, prioritizing 2-order route batching.
- **Surge-Aware Assignment**: When unassigned `READY` demand exceeds nearby rider supply, the search radius expands from $5\text{ km}$ to $10\text{ km}$.
- **Payment Webhooks**: Validates `X-Signature: t=<unix>,v1=<hex HMAC-SHA256>` against raw request bytes within a $\pm 300\text{s}$ replay window, deduplicates `provider_event_id` via PostgreSQL unique constraint, and verifies minor-unit amount before marking the order `PAID`.
- **Grounded Support**: `POST /api/support/ask` queries live PostgreSQL and Redis state via explicit tool functions before answering, persisting a categorical `delay_reason` on late-order inquiries.
