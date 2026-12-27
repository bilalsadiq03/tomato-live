from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.core.config import get_settings
from app.core.database import check_database, close_database
from app.core.redis import check_redis, create_redis_client
from app.core.exceptions import register_exception_handlers
from app.core.rate_limit import RateLimitMiddleware

from app.api.routes import auth, evaluation, orders, riders, payments, support


settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize Redis connection.
    redis = create_redis_client()
    app.state.redis = redis

    # Verify infrastructure connections.
    await check_database()
    await check_redis(redis)

    print("Tomato Live API started successfully.")

    yield

    # Close connections during shutdown.
    await redis.aclose()
    await close_database()

    print("Tomato Live API shut down.")


app = FastAPI(
    title=settings.APP_NAME,
    description="Real-time food delivery and rider dispatch backend.",
    version="1.0.0",
    lifespan=lifespan,
)

# Register consistent error responses.
register_exception_handlers(app)
app.add_middleware(RateLimitMiddleware)

# Register API routers.
app.include_router(auth.router)
app.include_router(evaluation.router)
app.include_router(orders.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(support.router)


@app.get("/", tags=["Health"])
async def root():
    return {
        "message": "Welcome to Tomato Live API",
        "status": "running",
    }


@app.get("/api/health", tags=["Health"])
async def health_check():
    return {
        "status": "healthy",
        "service": "tomato-live",
    }
