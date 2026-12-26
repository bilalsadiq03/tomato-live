
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.models.actors import Rider
from app.schemas.location import RiderLocationUpdate
from app.services.location_service import (
    update_rider_location,
    get_rider_location,
    find_nearby_riders,
)


router = APIRouter(prefix="/api/riders", tags=["Riders"])


@router.post("/{rider_id}/location")
async def update_location(
    rider_id: uuid.UUID,
    data: RiderLocationUpdate,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Only riders can submit their own GPS coordinates.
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

    redis = request.app.state.redis

    location = await update_rider_location(
        redis=redis,
        rider_id=str(rider.id),
        lat=data.lat,
        lng=data.lng,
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
    # Location lookup is restricted to admins for now.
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
