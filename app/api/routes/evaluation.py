
import secrets
import uuid
import time

from fastapi import Request

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import hash_password, create_access_token
from app.models.user import User
from app.models.actors import Customer, Restaurant, Rider
from app.schemas.evaluation import CreateActorsRequest


router = APIRouter(prefix="/api/eval", tags=["Evaluation"])


@router.post("/actors")
async def create_actors(
    data: CreateActorsRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if not settings.ENABLE_EVAL_ENDPOINTS:
        raise HTTPException(
            status_code=404,
            detail="Not found",
        )

    result = {
        "riders": [],
        "restaurants": [],
        "customers": [],
    }

    created_riders = []

    try:
        for _ in range(data.riders):
            user = User(
                email=f"eval-{uuid.uuid4()}@tomato.local",
                full_name="Evaluation Rider",
                hashed_password=hash_password(
                    secrets.token_urlsafe(24)
                ),
                role="rider",
            )

            db.add(user)
            await db.flush()

            rider = Rider(
                user_id=user.id,
                capacity=data.rider_capacity,
                is_available=True,
            )

            db.add(rider)
            await db.flush()

            token = create_access_token(user.id, user.role)

            result["riders"].append({
                "id": str(rider.id),
                "token": token,
                "capacity": rider.capacity,
            })

            created_riders.append(rider.id)

        for index in range(data.restaurants):
            user = User(
                email=f"eval-{uuid.uuid4()}@tomato.local",
                full_name="Evaluation Restaurant",
                hashed_password=hash_password(
                    secrets.token_urlsafe(24)
                ),
                role="restaurant",
            )

            db.add(user)
            await db.flush()

            restaurant = Restaurant(
                user_id=user.id,
                name=f"Evaluation Restaurant {index + 1}",
                latitude=data.near.lat,
                longitude=data.near.lng,
            )

            db.add(restaurant)
            await db.flush()

            result["restaurants"].append({
                "id": str(restaurant.id),
                "token": create_access_token(
                    user.id,
                    user.role,
                ),
            })

        for _ in range(data.customers):
            user = User(
                email=f"eval-{uuid.uuid4()}@tomato.local",
                full_name="Evaluation Customer",
                hashed_password=hash_password(
                    secrets.token_urlsafe(24)
                ),
                role="customer",
            )

            db.add(user)
            await db.flush()

            customer = Customer(user_id=user.id)
            db.add(customer)
            await db.flush()

            result["customers"].append({
                "id": str(customer.id),
                "token": create_access_token(
                    user.id,
                    user.role,
                ),
            })

        await db.commit()

    except Exception:
        await db.rollback()
        raise

    # Initialize rider positions in Redis GEO.
    if created_riders:
        redis = request.app.state.redis
        now = time.time()

        geo_members = []

        for rider_id in created_riders:
            geo_members.extend([
                data.near.lng,
                data.near.lat,
                str(rider_id),
            ])

        if geo_members:
            await redis.geoadd(
                "riders:locations",
                geo_members,
            )

        for rider_id in created_riders:
            await redis.set(
                f"rider:last_seen:{rider_id}",
                now,
            )

    return result
