
import uuid
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.models.actors import Rider
from app.models.order import Order
from app.models.dispatch_offer import DispatchOffer
from app.schemas.location import RiderLocationUpdate
from app.services.location_service import (
    update_rider_location,
    get_rider_location,
    find_nearby_riders,
)


router = APIRouter(prefix="/api/riders", tags=["Riders"])


# --------------------------------------------------
# RIDER LOCATION
# --------------------------------------------------

@router.post("/{rider_id}/location")
async def update_location(
    rider_id: uuid.UUID,
    data: RiderLocationUpdate,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "rider":
        raise HTTPException(403, "Only riders can update locations")

    rider_result = await db.execute(
        select(Rider).where(
            Rider.id == rider_id,
            Rider.user_id == current_user.id,
        )
    )
    rider = rider_result.scalar_one_or_none()

    if not rider:
        raise HTTPException(403, "You cannot update this rider's location")

    location = await update_rider_location(
        redis=request.app.state.redis,
        rider_id=str(rider.id),
        lat=data.lat,
        lng=data.lng,
    )

    await request.app.state.redis.publish(
        f"rider:{rider.id}:location",
        json.dumps(location),
    )

    return {
        "message": "Location updated successfully",
        "location": location,
    }


@router.get("/{rider_id}/location")
async def read_location(
    rider_id: uuid.UUID,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "admin":
        raise HTTPException(403, "Admin access required")

    rider_result = await db.execute(
        select(Rider).where(Rider.id == rider_id)
    )
    rider = rider_result.scalar_one_or_none()

    if not rider:
        raise HTTPException(404, "Rider not found")

    location = await get_rider_location(
        request.app.state.redis,
        str(rider.id),
    )

    if not location:
        return {
            "rider_id": str(rider.id),
            "online": False,
            "location": None,
        }

    return location


@router.get("/nearby/search")
async def nearby_riders(
    request: Request,
    lat: float,
    lng: float,
    radius_km: float = 5,
    current_user=Depends(get_current_user),
):
    if current_user.role not in {"admin", "restaurant"}:
        raise HTTPException(403, "Not authorized")

    if not -90 <= lat <= 90 or not -180 <= lng <= 180:
        raise HTTPException(422, "Invalid coordinates")

    if not 0 < radius_km <= 50:
        raise HTTPException(422, "Radius must be between 0 and 50 km")

    riders = await find_nearby_riders(
        redis=request.app.state.redis,
        lat=lat,
        lng=lng,
        radius_km=radius_km,
    )

    return {
        "count": len(riders),
        "riders": riders,
    }


# --------------------------------------------------
# RIDER DISPATCH OFFERS
# --------------------------------------------------

@router.get("/{rider_id}/offers")
async def get_rider_offers(
    rider_id: uuid.UUID,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "rider":
        raise HTTPException(403, "Only riders can view delivery offers")

    rider_result = await db.execute(
        select(Rider).where(
            Rider.id == rider_id,
            Rider.user_id == current_user.id,
        )
    )
    rider = rider_result.scalar_one_or_none()

    if not rider:
        raise HTTPException(403, "You cannot view this rider's offers")

    now = datetime.now(timezone.utc)

    result = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.rider_id == rider.id,
            DispatchOffer.status == "PENDING",
            DispatchOffer.expires_at > now,
        ).order_by(DispatchOffer.created_at.desc())
    )

    offers = result.scalars().all()

    return {
        "offers": [
            {
                "offer_id": str(offer.id),
                "order_id": str(offer.order_id),
            }
            for offer in offers
        ]
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_rider_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "rider":
        raise HTTPException(403, "Only riders can accept delivery offers")

    # Verify that this rider belongs to the logged-in user.
    rider_result = await db.execute(
        select(Rider).where(
            Rider.id == rider_id,
            Rider.user_id == current_user.id,
        )
    )
    rider = rider_result.scalar_one_or_none()

    if not rider:
        raise HTTPException(403, "You cannot accept offers for this rider")

    # Find the offer first to discover which order must be locked.
    offer_result = await db.execute(
        select(DispatchOffer).where(
            DispatchOffer.id == offer_id,
            DispatchOffer.rider_id == rider.id,
        )
    )
    initial_offer = offer_result.scalar_one_or_none()

    if not initial_offer:
        raise HTTPException(404, "Offer not found")

    # Lock order first. This serializes competing acceptance attempts
    # for the same order.
    order_result = await db.execute(
        select(Order)
        .where(Order.id == initial_offer.order_id)
        .with_for_update()
    )
    order = order_result.scalar_one_or_none()

    if not order:
        raise HTTPException(404, "Order not found")

    # Lock rider next. This serializes capacity checks across
    # different orders offered to the same rider.
    locked_rider_result = await db.execute(
        select(Rider)
        .where(Rider.id == rider.id)
        .with_for_update()
    )
    locked_rider = locked_rider_result.scalar_one_or_none()

    if not locked_rider:
        raise HTTPException(404, "Rider not found")

    # Re-read and lock the offer after acquiring the order and rider locks.
    offer_result = await db.execute(
        select(DispatchOffer)
        .where(
            DispatchOffer.id == offer_id,
            DispatchOffer.rider_id == locked_rider.id,
        )
        .with_for_update()
    )
    offer = offer_result.scalar_one_or_none()

    if not offer:
        raise HTTPException(404, "Offer not found")

    now = datetime.now(timezone.utc)

    if offer.status != "PENDING":
        raise HTTPException(409, "This offer is no longer pending")

    if offer.expires_at <= now:
        offer.status = "EXPIRED"
        offer.responded_at = now
        await db.commit()
        raise HTTPException(409, "This offer has expired")

    if order.payment_status != "PAID":
        raise HTTPException(409, "Order payment is not complete")

    if order.rider_id is not None:
        raise HTTPException(409, "This order has already been assigned")

    if order.status != "READY":
        raise HTTPException(409, "This order cannot be assigned")

    if not locked_rider.is_available:
        raise HTTPException(409, "Rider is currently unavailable")

    # Count orders that are currently occupying rider capacity.
    active_orders_result = await db.execute(
        select(func.count(Order.id)).where(
            Order.rider_id == locked_rider.id,
            Order.status.in_(["READY", "PICKED_UP"]),
        )
    )
    active_orders = active_orders_result.scalar_one()

    if active_orders >= locked_rider.capacity:
        raise HTTPException(409, "Rider has reached delivery capacity")

    # Assign the order and accept this offer in the same transaction.
    order.rider_id = locked_rider.id

    offer.status = "ACCEPTED"
    offer.responded_at = now

    # Other pending offers for this order are no longer valid.
    await db.execute(
        update(DispatchOffer)
        .where(
            DispatchOffer.order_id == order.id,
            DispatchOffer.id != offer.id,
            DispatchOffer.status == "PENDING",
        )
        .values(
            status="REJECTED",
            responded_at=now,
        )
    )

    await db.commit()

    await request.app.state.redis.publish(
        f"order:{order.id}:events",
        json.dumps({"type": "assignment", "order_id": str(order.id), "rider_id": str(locked_rider.id)}),
    )

    return {
        "message": "Delivery offer accepted successfully",
        "offer_id": str(offer.id),
        "order_id": str(order.id),
        "rider_id": str(locked_rider.id),
        "order_status": order.status,
    }
