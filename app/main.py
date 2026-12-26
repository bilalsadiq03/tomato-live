from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError

from app.core.config import settings
from app.core.database import close_database
from app.core.exceptions import (
    http_exception_handler,
    validation_exception_handler,
)
from app.core.redis import create_redis_client

from app.api.routes.health import router as health_router
from app.api.routes.auth import router as auth_router
from app.api.routes.evaluation import router as evaluation_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = create_redis_client()

    try:
        yield
    finally:
        await app.state.redis.aclose()
        await close_database()


app = FastAPI(
    title=settings.APP_NAME,
    description="Order dispatch and live tracking backend",
    version="1.0.0",
    docs_url="/docs",
    lifespan=lifespan,
)

app.add_exception_handler(
    HTTPException,
    http_exception_handler,
)

app.add_exception_handler(
    RequestValidationError,
    validation_exception_handler,
)

app.include_router(health_router, prefix="/api")


@app.get("/")
async def root():
    return {
        "message": "Welcome to Tomato Live API",
        "status": "running",
    }

app.include_router(auth_router, prefix="/api")
app.include_router(evaluation_router, prefix="/api")