from redis.asyncio import Redis

from app.core.config import settings


def create_redis_client() -> Redis:
    return Redis.from_url(
        settings.REDIS_URL,
        encoding="utf-8",
        decode_responses=True,
        health_check_interval=30,
    )


def get_redis() -> Redis:
    return create_redis_client()


async def check_redis(redis: Redis) -> bool:
    return bool(await redis.ping())
