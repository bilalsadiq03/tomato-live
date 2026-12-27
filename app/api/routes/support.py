import json
import math
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.models.actors import Customer, Restaurant, Rider
from app.models.order import Order
from app.services.location_service import get_rider_location

router = APIRouter(tags=["Support and Tracking"])
DELAY_REASONS = {"restaurant": "RESTAURANT_PREPARATION", "rider": "RIDER_AVAILABILITY", "traffic": "TRAFFIC", "weather": "WEATHER", "payment": "PAYMENT_VERIFICATION"}


class SupportQuestion(BaseModel):
    order_id: uuid.UUID
    question: str = Field(min_length=3, max_length=1000)


async def _authorized_order(order_id, user, db):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()
    if not order:
        raise HTTPException(404, "Order not found")
    if user.role == "admin":
        return order
    model = {"customer": Customer, "restaurant": Restaurant, "rider": Rider}.get(user.role)
    if model is None:
        raise HTTPException(403, "Not authorized")
    actor_result = await db.execute(select(model).where(model.user_id == user.id))
    actor = actor_result.scalar_one_or_none()
    owns = actor and ((user.role == "customer" and actor.id == order.customer_id) or (user.role == "restaurant" and actor.id == order.restaurant_id) or (user.role == "rider" and actor.id == order.rider_id))
    if not owns:
        raise HTTPException(403, "Not authorized to view this order")
    return order


async def _order_status_tool(order_id, db):
    row = await db.get(Order, order_id)
    if not row:
        return None
    return {"id": str(row.id), "status": row.status, "payment_status": row.payment_status, "total": float(row.total), "delay_reason": row.delay_reason, "rider_id": str(row.rider_id) if row.rider_id else None, "updated_at": row.updated_at.isoformat()}


async def _rider_location_tool(order, redis):
    if not order.rider_id:
        return None
    return await get_rider_location(redis, str(order.rider_id))


@router.post("/api/support/ask")
async def ask_support(data: SupportQuestion, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    order = await _authorized_order(data.order_id, user, db)
    # Explicit tool calls keep every factual answer tied to current database/Redis state.
    status_data = await _order_status_tool(order.id, db)
    location = await _rider_location_tool(order, request.app.state.redis)
    q = data.question.casefold()
    if any(word in q for word in ("late", "delay", "why")):
        reason = order.delay_reason or ("PAYMENT_VERIFICATION" if order.payment_status != "PAID" else "RIDER_AVAILABILITY" if not order.rider_id else "RESTAURANT_PREPARATION" if order.status in {"ACCEPTED", "READY"} else "OTHER_OPERATIONAL")
        order.delay_reason = reason
        status_data["delay_reason"] = reason
        await db.commit()
        answer = f"Order {order.id} is {status_data['status']}. The recorded operational delay category is {reason.replace('_', ' ').lower()}."
    elif any(word in q for word in ("where", "track", "location", "status")):
        if location:
            answer = f"Order {order.id} is {status_data['status']}. The rider's latest location is latitude {location['lat']:.5f}, longitude {location['lng']:.5f}."
        elif order.rider_id:
            answer = f"Order {order.id} is {status_data['status']}. The assigned rider has not sent a location ping in the last 60 seconds."
        else:
            answer = f"Order {order.id} is {status_data['status']}. A rider has not been assigned yet."
    else:
        answer = f"Order {order.id} is {status_data['status']}. Ask where the order is or why it is late for more detail."
    return {"answer": answer, "order": status_data, "tools_called": ["get_order_status", "get_rider_location"]}


@router.get("/api/orders/{order_id}/track")
async def track_order(order_id: uuid.UUID, request: Request, user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    order = await _authorized_order(order_id, user, db)
    initial = await _order_status_tool(order.id, db)
    destination_result = await db.execute(select(Restaurant).where(Restaurant.id == order.restaurant_id))
    destination = destination_result.scalar_one_or_none()
    destination_lat = destination.latitude if destination else None
    destination_lng = destination.longitude if destination else None
    # Do not hold a database connection for the lifetime of an SSE stream.
    await db.close()
    redis = request.app.state.redis
    channels = [f"order:{order.id}:events"]
    if order.rider_id:
        channels.append(f"rider:{order.rider_id}:location")

    async def stream():
        assigned_rider_id = str(order.rider_id) if order.rider_id else None
        pubsub = redis.pubsub()
        await pubsub.subscribe(*channels)
        try:
            yield f"event: snapshot\ndata: {json.dumps(initial)}\n\n"
            while not await request.is_disconnected():
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15)
                if message and message.get("data"):
                    payload = json.loads(message["data"])
                    if payload.get("type") == "assignment" and payload.get("rider_id"):
                        assigned_rider_id = str(payload["rider_id"])
                        channel = f"rider:{assigned_rider_id}:location"
                        if channel not in channels:
                            channels.append(channel)
                            await pubsub.subscribe(channel)
                    if "lat" in payload and assigned_rider_id:
                        # Road ETA is an estimate based on straight-line distance and 20 km/h.
                        if destination_lat is not None and destination_lng is not None:
                            lat1, lat2 = math.radians(payload["lat"]), math.radians(destination_lat)
                            dlat, dlng = lat2 - lat1, math.radians(destination_lng - payload["lng"])
                            a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
                            payload["eta_minutes"] = max(1, round(6371 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)) / 20 * 60))
                        payload["type"] = "location"
                    yield f"event: update\ndata: {json.dumps(payload)}\n\n"
                else:
                    yield ": keep-alive\n\n"
        finally:
            await pubsub.unsubscribe(*channels)
            await pubsub.aclose()

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
