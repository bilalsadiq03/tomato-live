
from pydantic import BaseModel, Field


class NearLocation(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class CreateActorsRequest(BaseModel):
    riders: int = Field(ge=0, le=500)
    restaurants: int = Field(ge=0, le=100)
    customers: int = Field(ge=0, le=500)

    near: NearLocation

    rider_capacity: int = Field(
        default=2,
        ge=1,
        le=20,
    )
