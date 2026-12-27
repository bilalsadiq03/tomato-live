
import hashlib
import json
import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError

from app.core.database import get_db
from app.api.dependencies import get_current_user
from app.models.actors import Customer, Restaurant, Rider
from app.models.order import Order
from app.models.idempotency import IdempotencyKey
from app.schemas.orders import (
    CreateOrderRequest,
    OrderStatusRequest,
)
from app.services.order_state import validate_transition
from app.services.dispatch_queue import enqueue_order


router = APIRouter(prefix="/api/orders", tags=["Orders"])


@router.post("")
async def create_order(
    data: CreateOrderRequest,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=8,
        max_length=255,
    ),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if current_user.role != "customer":
        raise HTTPException(403, "Only customers can create orders")

    customer_result = await db.execute(
        select(Customer).where(
            Customer.user_id == current_user.id
        )
    )
    customer = customer_result.scalar_one_or_none()

    if not customer:
        raise HTTPException(404, "Customer profile not found")

    restaurant_result = await db.execute(
        select(Restaurant).where(
            Restaurant.id == data.restaurant_id
        )
    )
    restaurant = restaurant_result.scalar_one_or_none()

    if not restaurant:
        raise HTTPException(404, "Restaurant not found")

    # Create a stable hash of the request payload.
    payload = data.model_dump(mode="json")
    request_hash = hashlib.sha256(
        json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()

    # Check whether this customer already used this key.
    existing_result = await db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.customer_id == customer.id,
            IdempotencyKey.key == idempotency_key,
        )
    )
    existing = existing_result.scalar_one_or_none()

    if existing:
        if existing.request_hash != request_hash:
            raise HTTPException(
                409,
                "Idempotency key was already used with a different request",
            )

        order_result = await db.execute(
            select(Order).where(Order.id == existing.order_id)
        )
        return order_result.scalar_one()

    # Calculate total on the backend.
    total = sum(
        item.unit_price * item.quantity
        for item in data.items
    )

    order = Order(
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        items=[item.model_dump(mode="json") for item in data.items],
        total=total,
        status="PLACED",
        payment_status="PENDING",
    )

    db.add(order)

    # Flush assigns the order ID before the idempotency record is created.
    await db.flush()

    idempotency_record = IdempotencyKey(
        customer_id=customer.id,
        key=idempotency_key,
        request_hash=request_hash,
        order_id=order.id,
    )

    db.add(idempotency_record)

    try:
        await db.commit()
    except IntegrityError:
        # Another concurrent request may have used the same key.
        await db.rollback()

        existing_result = await db.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.customer_id == customer.id,
                IdempotencyKey.key == idempotency_key,
            )
        )
        existing = existing_result.scalar_one_or_none()

        if not existing:
            raise HTTPException(409, "Could not create order")

        if existing.request_hash != request_hash:
            raise HTTPException(
                409,
                "Idempotency key was used with a different request",
            )

        order_result = await db.execute(
            select(Order).where(Order.id == existing.order_id)
        )
        return order_result.scalar_one()

    await db.refresh(order)
    return order


@router.get("/{order_id}")
async def get_order(
    order_id: uuid.UUID,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Order).where(Order.id == order_id)
    )
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(404, "Order not found")

    # Check that the caller is associated with this order.
    if current_user.role == "customer":
        actor_result = await db.execute(
            select(Customer).where(
                Customer.user_id == current_user.id
            )
        )
        actor = actor_result.scalar_one_or_none()
        if not actor or actor.id != order.customer_id:
            raise HTTPException(403, "Not authorized to view this order")

    elif current_user.role == "restaurant":
        actor_result = await db.execute(
            select(Restaurant).where(
                Restaurant.user_id == current_user.id
            )
        )
        actor = actor_result.scalar_one_or_none()
        if not actor or actor.id != order.restaurant_id:
            raise HTTPException(403, "Not authorized to view this order")

    elif current_user.role == "rider":
        actor_result = await db.execute(
            select(Rider).where(
                Rider.user_id == current_user.id
            )
        )
        actor = actor_result.scalar_one_or_none()
        if not actor or actor.id != order.rider_id:
            raise HTTPException(403, "Not authorized to view this order")

    elif current_user.role != "admin":
        raise HTTPException(403, "Not authorized")

    return order


@router.post("/{order_id}/status")
async def update_order_status(
    order_id: uuid.UUID,
    data: OrderStatusRequest,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
    )
    order = result.scalar_one_or_none()

    if not order:
        raise HTTPException(404, "Order not found")

    new_status = data.status.upper()

    # Only the appropriate actor may perform each transition.
    if new_status in {"ACCEPTED", "READY"}:
        if current_user.role not in {"restaurant", "admin"}:
            raise HTTPException(403, "Restaurant access required")

        if current_user.role == "restaurant":
            actor_result = await db.execute(
                select(Restaurant).where(
                    Restaurant.user_id == current_user.id
                )
            )
            actor = actor_result.scalar_one_or_none()
            if not actor or actor.id != order.restaurant_id:
                raise HTTPException(403, "Not your restaurant's order")

    elif new_status in {"PICKED_UP", "DELIVERED"}:
        if current_user.role not in {"rider", "admin"}:
            raise HTTPException(403, "Rider access required")

        if current_user.role == "rider":
            actor_result = await db.execute(
                select(Rider).where(
                    Rider.user_id == current_user.id
                )
            )
            actor = actor_result.scalar_one_or_none()
            if not actor or actor.id != order.rider_id:
                raise HTTPException(403, "This order is not assigned to you")

    elif new_status == "CANCELLED":
        if current_user.role not in {"customer", "restaurant", "admin"}:
            raise HTTPException(403, "Not authorized to cancel this order")

        if current_user.role == "customer":
            actor_result = await db.execute(
                select(Customer).where(
                    Customer.user_id == current_user.id
                )
            )
            actor = actor_result.scalar_one_or_none()
            if not actor or actor.id != order.customer_id:
                raise HTTPException(403, "Not your order")

        if current_user.role == "restaurant":
            actor_result = await db.execute(
                select(Restaurant).where(
                    Restaurant.user_id == current_user.id
                )
            )
            actor = actor_result.scalar_one_or_none()
            if not actor or actor.id != order.restaurant_id:
                raise HTTPException(403, "Not your restaurant's order")

    else:
        raise HTTPException(400, "Unknown order status")

    # Restaurant acceptance is blocked until the provider webhook marks payment paid.
    if new_status == "ACCEPTED" and order.payment_status != "PAID":
        raise HTTPException(409, "Order payment has not succeeded")

    try:
        validate_transition(order.status, new_status)
    except ValueError as exc:
        raise HTTPException(409, str(exc))

    order.status = new_status

    await db.commit()
    await db.refresh(order)

    # READY dispatch is queued only after the state change commits.
    if new_status == "READY":
        await enqueue_order(request.app.state.redis, str(order.id))

    await request.app.state.redis.publish(
        f"order:{order.id}:events",
        json.dumps({"type": "status", "order_id": str(order.id), "status": order.status}),
    )

    return order
