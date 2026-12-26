from fastapi import APIRouter, Request
from sqlalchemy import text

from app.core.database import engine

router = APIRouter(tags=["Health"])


@router.get("/health")
async def health_check(request: Request):
    database_status = "healthy"
    redis_status = "healthy"

    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception:
        database_status = "unhealthy"

    try:
        await request.app.state.redis.ping()
    except Exception:
        redis_status = "unhealthy"

    overall_status = (
        "healthy"
        if database_status == "healthy"
        and redis_status == "healthy"
        else "degraded"
    )

    return {
        "status": overall_status,
        "services": {
            "api": "healthy",
            "database": database_status,
            "redis": redis_status,
        },
    }
