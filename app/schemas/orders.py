
from uuid import UUID
from decimal import Decimal
from pydantic import BaseModel, Field


class OrderItemRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    quantity: int = Field(gt=0, le=50)
    unit_price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)


class CreateOrderRequest(BaseModel):
    restaurant_id: UUID
    items: list[OrderItemRequest] = Field(min_length=1, max_length=50)


class OrderStatusRequest(BaseModel):
    status: str


class OrderResponse(BaseModel):
    id: UUID
    status: str
    payment_status: str
    total: Decimal
