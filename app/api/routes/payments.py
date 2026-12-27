import hashlib
import hmac
import json
import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.models.order import Order
from app.models.payment_event import PaymentEvent

router = APIRouter(prefix="/api/payments", tags=["Payments"])
SIGNATURE_RE = re.compile(r"^t=(\d+),v1=([0-9a-fA-F]{64})$")
MAX_CLOCK_SKEW_SECONDS = 300


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str = Header(..., alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()
    match = SIGNATURE_RE.fullmatch(x_signature.strip())
    if not match:
        raise HTTPException(401, "Invalid payment signature")
    timestamp, supplied = match.groups()
    if abs(int(time.time()) - int(timestamp)) > MAX_CLOCK_SKEW_SECONDS:
        raise HTTPException(401, "Payment signature timestamp is outside the allowed window")
    signed = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(settings.PAYMENT_WEBHOOK_SECRET.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied.lower()):
        raise HTTPException(401, "Invalid payment signature")
    try:
        payload = json.loads(raw_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(400, "Invalid JSON body")
    if not isinstance(payload, dict) or payload.get("type") != "payment.succeeded":
        raise HTTPException(400, "Unsupported payment event")
    event_id = payload.get("id")
    data = payload.get("data") or {}
    try:
        order_id = uuid.UUID(str(data["order_id"]))
        amount = data["amount"]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "Event requires a valid order_id and amount in minor units")
    if (
        not isinstance(event_id, str)
        or not event_id
        or len(event_id) > 255
        or isinstance(amount, bool)
        or not isinstance(amount, int)
        or amount < 0
    ):
        raise HTTPException(422, "Invalid event id or amount")

    # Claim the event id before applying the payment. The unique constraint
    # is the final defense against simultaneous provider retries.
    db.add(PaymentEvent(provider_event_id=event_id, event_type=payload["type"]))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return {"received": True, "duplicate": True}

    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if not order:
        await db.rollback()
        raise HTTPException(404, "Order not found")
    expected_amount = int(order.total * 100)
    if amount != expected_amount:
        await db.rollback()
        raise HTTPException(409, "Payment amount does not match order total")
    if order.payment_status == "PAID":
        await db.commit()
        return {"received": True, "duplicate": True}
    order.payment_status = "PAID"
    await db.commit()
    return {"received": True, "duplicate": False, "order_id": str(order.id), "payment_status": order.payment_status}
