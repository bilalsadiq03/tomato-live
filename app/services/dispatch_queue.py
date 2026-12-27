from redis.asyncio import Redis


DISPATCH_QUEUE = "dispatch:orders"


async def enqueue_order(
    redis: Redis,
    order_id: str,
) -> None:
    """
    Add an order ID to the dispatch queue.

    The worker will process it asynchronously.
    """
    await redis.rpush(DISPATCH_QUEUE, str(order_id))


async def dequeue_order(
    redis: Redis,
    timeout: int = 5,
) -> str | None:
    """
    Wait for an order in the queue.

    Returns the order ID, or None if the timeout expires.
    """
    result = await redis.blpop(
        DISPATCH_QUEUE,
        timeout=timeout,
    )

    if result is None:
        return None

    _, order_id = result
    return order_id


async def get_queue_length(redis: Redis) -> int:
    """Return the number of orders waiting for dispatch."""
    return await redis.llen(DISPATCH_QUEUE)