# Tomato Live

Real-time food delivery, order dispatch, and live rider tracking backend built with **FastAPI**, **PostgreSQL**, and **Redis**.

The system is split into two runtime processes sharing PostgreSQL and Redis:
- **API (`app.main:app`)**: Serves HTTP endpoints, SSE order tracking, idempotent order creation, HMAC-verified payment webhooks, and support queries.
- **Dispatch Worker (`app.workers.dispatch_worker`)**: Consumes `READY` orders from the Redis dispatch queue, sends 30-second offers to the nearest eligible online rider, and expires/requeues timed-out offers.

---

## Tech Stack

- **Web & Async API**: FastAPI, Uvicorn, Pydantic Settings
- **Database & Migrations**: PostgreSQL 16, SQLAlchemy (async + `asyncpg`), Alembic
- **Cache, GEO & Messaging**: Redis 7 (GEO rider coordinates, dispatch queue, Pub/Sub for SSE)
- **Auth & Security**: JWT (`PyJWT`), Argon2 password hashing (`pwdlib` + `argon2-cffi`), HMAC-SHA256 webhook verification
- **Testing**: `httpx`, `pytest`, `pytest-asyncio`, and an end-to-end `scripts/smoke_test.py`

---

## Quick Start (Docker Compose)

1. **Start Docker Desktop**.
2. **Create `.env` from the example**:
   ```powershell
   Copy-Item .env.example .env
   ```
   > Replace `JWT_SECRET` with a high-entropy secret (at least 32 random bytes) for any shared or production deployment. Keep `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` and `ENABLE_EVAL_ENDPOINTS=true` when running local evaluation or smoke tests.
3. **Build and start all services** (PostgreSQL, Redis, API, and Dispatch Worker):
   ```powershell
   docker compose up --build -d
   ```
   The API container automatically runs `alembic upgrade head` before starting Uvicorn.
4. **Verify the service**:
   - Health check: `http://localhost:8000/api/health`
   - Interactive OpenAPI docs: `http://localhost:8000/docs`

### Useful Docker Commands

```powershell
# Follow logs
docker compose logs -f api
docker compose logs -f worker

# Stop services (preserves database and Redis volumes)
docker compose down

# Stop services and wipe local data volumes
docker compose down -v
```

---

## Running Locally Without Docker (API + Worker)

If PostgreSQL and Redis are already running (for example, via `docker compose up -d postgres redis`):

```powershell
# 1. Activate virtual environment and install dependencies
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 2. Apply database migrations
alembic upgrade head

# 3. Start the API server
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# 4. In a separate terminal, start the dispatch worker
python -m app.workers.dispatch_worker
```

---

## Environment Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `APP_NAME` | `Tomato Live` | Application title shown in OpenAPI docs |
| `ENVIRONMENT` | `development` | Runtime environment name |
| `DEBUG` | `false` | Debug flag |
| `DATABASE_URL` | *(required)* | Async SQLAlchemy PostgreSQL URL (`postgresql+asyncpg://...`) |
| `REDIS_URL` | *(required)* | Redis URL used for GEO, dispatch queue, and Pub/Sub |
| `JWT_SECRET` | *(required)* | Secret key for signing bearer JWTs |
| `JWT_ALGORITHM` | `HS256` | JWT signing algorithm |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `60` | Bearer token lifetime in minutes |
| `PAYMENT_WEBHOOK_SECRET` | *(required)* | HMAC-SHA256 secret for `/api/payments/webhook` |
| `ENABLE_EVAL_ENDPOINTS` | `false` | Enables `POST /api/eval/actors` when `true` |
| `RATE_LIMIT_ENABLED` | `true` | Enables Redis-backed per-IP fixed-window rate limiting |
| `RATE_LIMIT_REQUESTS` | `5000` | Maximum requests allowed per IP per window |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Rate limit window duration in seconds |

> **Deployment note**: Deploy `api` and `worker` as separate processes from the same image with identical database and Redis configuration. For multi-replica API deployments, run `alembic upgrade head` as a single release job rather than inside each replica's startup command.

---

## API Overview

| Domain | Endpoints | Notes |
| --- | --- | --- |
| **Health** | `GET /`, `GET /api/health` | Service status and readiness |
| **Auth** | `POST /auth/register`, `POST /auth/login`, `GET /auth/me` | Customer registration, JWT login, current user profile |
| **Evaluation** | `POST /api/eval/actors` | Seeds riders, restaurants, and customers with tokens (requires `ENABLE_EVAL_ENDPOINTS=true`) |
| **Orders** | `POST /api/orders`, `GET /api/orders/{order_id}`, `POST /api/orders/{order_id}/status` | Idempotent order creation (`Idempotency-Key`), retrieval, and state transitions |
| **Payments** | `POST /api/payments/webhook` | HMAC-SHA256 verified payment events with replay/duplicate protection |
| **Riders** | `POST /api/riders/{rider_id}/location`, `GET /api/riders/{rider_id}/location`, `GET /api/riders/nearby/search`, `GET /api/riders/{rider_id}/offers`, `POST /api/riders/{rider_id}/offers/{offer_id}/accept` | Heartbeat/GEO updates, nearby search, offer polling, and transactional offer acceptance |
| **Tracking & Support** | `GET /api/orders/{order_id}/track`, `POST /api/support/ask` | Real-time SSE stream (`snapshot` + `update` events with `eta_minutes`) and state-grounded support answers |

### Core Domain Rules

- **Order Lifecycle**: `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` (cancellable before pickup).
  - Transitioning to `ACCEPTED` requires a successful payment webhook.
  - Transitioning to `READY` enqueues the order for rider dispatch.
- **Dispatch & Concurrency**:
  - The worker dispatches one **30-second** offer at a time to the best eligible online rider with available capacity.
  - **Route Batching**: Riders with `capacity >= 2` and 1 active order at the same or nearby restaurant (`<= 1.5 km`) are prioritized to batch 2 compatible orders on one route.
  - **Surge-Aware Assignment**: When unassigned `READY` demand exceeds nearby rider supply, the dispatch radius expands from `5 km` to `10 km` and reports a `surge_multiplier`.
  - Expired offers are marked and the order is requeued automatically.
  - Accepting an offer locks the order and rider rows, revalidates deadline and capacity in PostgreSQL, and assigns the rider in a single transaction.
- **Rate Limiting**: Redis-backed fixed-window rate limiting (`RateLimitMiddleware`) returns HTTP `429` with `Retry-After` and `X-RateLimit-*` headers when exceeded.
- **Rider Presence**: Redis GEO tracks live coordinates (`lat`, `lng`). Heartbeats older than **60 seconds** are treated as offline.
- **Payment Webhook Security**: Expects `X-Signature: t=<unix-seconds>,v1=<hex HMAC-SHA256(secret, timestamp + "." + raw_body)>`. Events older than 5 minutes are rejected, and event IDs are deduplicated in PostgreSQL.
- **Support Grounding**: `POST /api/support/ask` reads persisted order and rider state from PostgreSQL and Redis; late-order inquiries record a categorical `delay_reason` on the order.

---

## Testing

### Automated Smoke Test

With the Compose stack running (`ENABLE_EVAL_ENDPOINTS=true` and `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test`):

```powershell
python scripts/smoke_test.py
```

### Dispatch Race Integration Tests (`pytest`)

```powershell
pytest -v
```

### High-Volume Load Simulator (100 Riders, 200 Orders)

```powershell
python scripts/simulate_load.py
```

### Manual Walkthrough

See [TESTING.md](TESTING.md) for a step-by-step PowerShell walkthrough covering actor seeding, idempotency, signed payment webhooks, dispatch, SSE tracking, support queries, and role/state-machine checks.

---

## Project Structure

```text
.
├── alembic/                  # Database migrations and Alembic configuration
├── app/
│   ├── api/
│   │   ├── dependencies.py   # Auth, DB, and Redis dependencies
│   │   └── routes/           # HTTP routes (auth, orders, riders, payments, support, evaluation, health)
│   ├── core/                 # Settings, async DB engine, Redis client, JWT/hashing, exception handlers
│   ├── models/               # SQLAlchemy ORM models (User, actors, Order, DispatchOffer, PaymentEvent, Idempotency)
│   ├── schemas/              # Pydantic request/response schemas
│   ├── services/             # Order state machine, Redis GEO/queue, and dispatch logic
│   ├── workers/              # Background dispatch worker (dispatch_worker.py)
│   └── main.py               # FastAPI application entrypoint and lifespan
├── scripts/
│   └── smoke_test.py         # End-to-end smoke test against a running stack
├── docker-compose.yml        # PostgreSQL, Redis, API, and worker services
├── Dockerfile                # Python 3.12 container image for API and worker
├── requirements.txt          # Python dependencies
└── TESTING.md                # Step-by-step manual verification guide
```
