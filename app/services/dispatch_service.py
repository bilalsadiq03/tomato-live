import math
import uuid
from datetime import datetime, timedelta, timezone

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.actors import Restaurant, Rider
from app.models.dispatch_offer import DispatchOffer
from app.models.order import Order
from app.services.location_service import find_nearby_riders


OFFER_TIMEOUT_SECONDS = 30
DEFAULT_DISPATCH_RADIUS_KM = 5
SURGE_DISPATCH_RADIUS_KM = 10
BATCH_RESTAURANT_RADIUS_KM = 1.5
BATCH_RIDER_RADIUS_KM = 2.0


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


async def _compute_surge_multiplier(db: AsyncSession, supply_count: int) -> float:
    ready_count_result = await db.execute(
        select(func.count(Order.id)).where(
            Order.status == "READY",
            Order.rider_id.is_(None),
        )
    )
    demand = ready_count_result.scalar_one()
    if supply_count <= 0:
        return 2.0 if demand > 0 else 1.0
    ratio = demand / supply_count
    if ratio <= 1.0:
        return 1.0
    return round(min(3.0, ratio), 2)


async def dispatch_order(
    db: AsyncSession,
    redis: Redis,
    order_id: uuid.UUID,
):
    """Find the best eligible rider (with route batching & surge awareness) and create one offer."""
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()

    if not order:
        return {"status": "order_not_found"}

    if order.payment_status != "PAID":
        return {"status": "payment_pending"}

    if order.rider_id is not None:
        return {"status": "already_assigned"}

    if order.status != "READY":
        return {"status": "invalid_order_status"}

    now = datetime.now(timezone.utc)

    pending_result = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.order_id == order_id,
            DispatchOffer.status == "PENDING",
            DispatchOffer.expires_at > now,
        )
    )
    if pending_result.scalar_one_or_none():
        return {"status": "offer_already_pending"}

    restaurant_result = await db.execute(
        select(Restaurant).where(Restaurant.id == order.restaurant_id)
    )
    restaurant = restaurant_result.scalar_one_or_none()
    if not restaurant:
        return {"status": "restaurant_not_found"}

    nearby_riders = await find_nearby_riders(
        redis,
        lat=restaurant.latitude,
        lng=restaurant.longitude,
        radius_km=DEFAULT_DISPATCH_RADIUS_KM,
    )

    surge_multiplier = await _compute_surge_multiplier(db, len(nearby_riders))
    if surge_multiplier > 1.2 or not nearby_riders:
        nearby_riders = await find_nearby_riders(
            redis,
            lat=restaurant.latitude,
            lng=restaurant.longitude,
            radius_km=SURGE_DISPATCH_RADIUS_KM,
        )

    if not nearby_riders:
        await db.commit()
        return {"status": "no_available_rider", "surge_multiplier": surge_multiplier}

    # Pre-score candidates for route batching and surge-aware assignment,
    # then lock and re-verify inside PostgreSQL before creating the offer.
    rider_distances = {uuid.UUID(item["rider_id"]): item["distance_km"] for item in nearby_riders}
    candidate_ids = list(rider_distances.keys())

    # Batch-fetch active orders for candidates to detect route-batching opportunities.
    active_orders_rows = await db.execute(
        select(Order.rider_id, Restaurant.latitude, Restaurant.longitude)
        .join(Restaurant, Restaurant.id == Order.restaurant_id)
        .where(
            Order.rider_id.in_(candidate_ids),
            Order.status.in_(["READY", "PICKED_UP"]),
        )
    )
    rider_active_restaurants: dict[uuid.UUID, list[tuple[float, float]]] = {}
    for r_id, r_lat, r_lng in active_orders_rows.all():
        rider_active_restaurants.setdefault(r_id, []).append((r_lat, r_lng))

    def _candidate_score(rid: uuid.UUID) -> float:
        dist = rider_distances[rid]
        score = dist
        active_locs = rider_active_restaurants.get(rid, [])
        if len(active_locs) == 1 and dist <= BATCH_RIDER_RADIUS_KM:
            rest_dist = _haversine_km(
                restaurant.latitude,
                restaurant.longitude,
                active_locs[0][0],
                active_locs[0][1],
            )
            if rest_dist <= BATCH_RESTAURANT_RADIUS_KM:
                # Prefer batching a second compatible order onto the same route.
                score -= 1.0
        return score

    ranked_ids = sorted(candidate_ids, key=_candidate_score)

    for rider_id in ranked_ids:
        rider_result = await db.execute(
            select(Rider)
            .where(Rider.id == rider_id)
            .with_for_update()
        )
        rider = rider_result.scalar_one_or_none()

        if not rider or not rider.is_available:
            continue

        active_orders_result = await db.execute(
            select(func.count(Order.id)).where(
                Order.rider_id == rider_id,
                Order.status.in_(["READY", "PICKED_UP"]),
            )
        )
        active_orders = active_orders_result.scalar_one()

        pending_offers_result = await db.execute(
            select(func.count(DispatchOffer.id)).where(
                DispatchOffer.rider_id == rider_id,
                DispatchOffer.status == "PENDING",
                DispatchOffer.expires_at > now,
            )
        )
        pending_offers = pending_offers_result.scalar_one()

        if active_orders + pending_offers >= rider.capacity:
            continue

        existing_result = await db.execute(
            select(DispatchOffer).where(
                DispatchOffer.order_id == order_id,
                DispatchOffer.rider_id == rider_id,
            )
        )
        if existing_result.scalar_one_or_none():
            continue

        offer = DispatchOffer(
            order_id=order_id,
            rider_id=rider_id,
            status="PENDING",
            expires_at=now + timedelta(seconds=OFFER_TIMEOUT_SECONDS),
        )

        db.add(offer)
        await db.commit()

        return {
            "status": "offer_created",
            "offer_id": str(offer.id),
            "order_id": str(order_id),
            "rider_id": str(rider_id),
            "expires_at": offer.expires_at.isoformat(),
            "batched": active_orders > 0,
            "surge_multiplier": surge_multiplier,
        }

    await db.commit()
    return {"status": "no_available_rider", "surge_multiplier": surge_multiplier}
