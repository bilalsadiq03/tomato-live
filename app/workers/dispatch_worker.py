import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, exists

from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis
from app.models.dispatch_offer import DispatchOffer
from app.models.order import Order
from app.services.dispatch_queue import (
    dequeue_order,
    enqueue_order,
)
from app.services.dispatch_service import dispatch_order


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2
RECOVERY_INTERVAL_SECONDS = 5


async def process_order(order_id: str, redis):
    """Process one order from the dispatch queue."""

    try:
        parsed_order_id = uuid.UUID(order_id)

        async with AsyncSessionLocal() as db:
            result = await dispatch_order(
                db=db,
                redis=redis,
                order_id=parsed_order_id,
            )

        logger.info(
            "Dispatch result for order %s: %s",
            order_id,
            result,
        )

        if result["status"] == "no_available_rider":
            logger.info("No rider currently available for order %s", order_id)

    except ValueError:
        logger.exception("Invalid order ID: %s", order_id)

    except Exception:
        logger.exception(
            "Failed to process order %s. Requeuing.",
            order_id,
        )
        await enqueue_order(redis, order_id)


async def recover_ready_orders(redis):
    """Repair the DB-commit/Redis-publish gap and retry orders with no rider.

    READY orders without a current unexpired offer are scanned periodically.
    Dispatch remains idempotent under duplicate queue entries because it locks
    the order row and checks assignment and active offers in PostgreSQL.
    """
    active_offer = exists().where(
        DispatchOffer.order_id == Order.id,
        DispatchOffer.status == "PENDING",
        DispatchOffer.expires_at > datetime.now(timezone.utc),
    )
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Order.id).where(
                Order.status == "READY",
                Order.rider_id.is_(None),
                ~active_offer,
            ).limit(500)
        )
        for order_id in result.scalars():
            await enqueue_order(redis, str(order_id))


async def expire_pending_offers(redis):
    """
    Mark expired offers and requeue their orders.

    Row locks prevent multiple workers from expiring
    the same offer simultaneously.
    """

    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(DispatchOffer)
            .where(
                DispatchOffer.status == "PENDING",
                DispatchOffer.expires_at <= now,
            )
            .with_for_update(skip_locked=True)
        )

        expired_offers = result.scalars().all()

        order_ids = set()

        for offer in expired_offers:
            offer.status = "EXPIRED"
            offer.responded_at = now
            order_ids.add(str(offer.order_id))

        await db.commit()

    for order_id in order_ids:
        await enqueue_order(redis, order_id)
        logger.info(
            "Expired offer. Requeued order %s",
            order_id,
        )


async def run_worker():
    """Main background worker loop."""

    redis = get_redis()

    logger.info("Tomato Live dispatch worker started.")
    last_recovery = 0.0

    try:
        while True:
            try:
                # Check for expired offers.
                await expire_pending_offers(redis)

                # Periodic recovery also retries when riders were offline and
                # closes the small crash window after a database commit.
                if asyncio.get_running_loop().time() - last_recovery >= RECOVERY_INTERVAL_SECONDS:
                    await recover_ready_orders(redis)
                    last_recovery = asyncio.get_running_loop().time()

                # Wait for an order from Redis.
                order_id = await dequeue_order(
                    redis,
                    timeout=POLL_INTERVAL_SECONDS,
                )

                if order_id:
                    await process_order(order_id, redis)

            except Exception:
                logger.exception("Worker loop error.")
                await asyncio.sleep(3)

    finally:
        await redis.aclose()
        logger.info("Dispatch worker stopped.")


if __name__ == "__main__":
    asyncio.run(run_worker())
