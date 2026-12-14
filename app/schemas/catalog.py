import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class MovieOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    description: str | None = None
    duration_minutes: int
    language: str
    genre: str
    poster_url: str | None = None


class TheatreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    city: str
    address: str | None = None


class ScreenOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    theatre_id: uuid.UUID
    name: str


class ShowOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    movie_id: uuid.UUID
    screen_id: uuid.UUID
    starts_at: datetime
    ends_at: datetime
    price_cents: int
    currency: str


class SeatOut(BaseModel):
    label: str
    row_label: str
    seat_number: int
    seat_type: str
    status: Literal["AVAILABLE", "HELD", "CONFIRMED"]
    expires_at: datetime | None = None


class SeatsResponse(BaseModel):
    show_id: uuid.UUID
    seats: list[SeatOut]
