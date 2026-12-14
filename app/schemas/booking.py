import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.booking import BookingStatus
from app.models.payment import PaymentStatus

_SEAT_RE = re.compile(r"^[A-Z]{1,2}\d{1,3}$")


def normalize_seat_labels(values: list[str]) -> list[str]:
    normalized: list[str] = []
    for raw in values:
        label = str(raw).strip().upper()
        if not _SEAT_RE.match(label):
            raise ValueError(f"Invalid seat label: {raw!r}. Expected e.g. 'A1'.")
        if label not in normalized:
            normalized.append(label)
    return normalized


class HoldCreate(BaseModel):
    show_id: uuid.UUID
    seat_ids: list[str] = Field(min_length=1, max_length=4, description="Seat labels, max 4 per user.")

    @field_validator("seat_ids")
    @classmethod
    def validate_seats(cls, values: list[str]) -> list[str]:
        labels = normalize_seat_labels(values)
        if len(labels) != len(values):
            raise ValueError("Duplicate seat labels are not allowed.")
        return labels


class HoldOut(BaseModel):
    hold_id: uuid.UUID
    show_id: uuid.UUID
    user_id: str
    seat_ids: list[str]
    status: str
    expires_at: datetime
    remaining_seconds: int | None = None


PaymentScenario = Literal["success", "failure", "timeout"]


class BookingConfirmRequest(BaseModel):
    hold_id: uuid.UUID
    # Test/mock-provider controls only. A real system never trusts the client
    # for payment outcome; the provider webhook is authoritative there.
    payment_scenario: PaymentScenario = "success"


class BookingSeatOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    seat_label: str
    state: str


class BookingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    show_id: uuid.UUID
    user_id: str
    hold_id: uuid.UUID | None = None
    status: BookingStatus
    total_amount_cents: int
    currency: str
    failure_reason: str | None = None
    seats: list[BookingSeatOut] = []


class PaymentCreateRequest(BaseModel):
    booking_id: uuid.UUID | None = None
    hold_id: uuid.UUID | None = None
    amount_cents: int | None = Field(default=None, gt=0)
    currency: str = "INR"
    payment_scenario: PaymentScenario = "success"


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    booking_id: uuid.UUID | None = None
    hold_id: uuid.UUID | None = None
    amount_cents: int
    currency: str
    status: PaymentStatus
    provider: str
    provider_ref: str | None = None
    failure_reason: str | None = None


class WebhookPayload(BaseModel):
    event_id: str = Field(min_length=1, max_length=255)
    payment_id: uuid.UUID | None = None
    provider_ref: str | None = None
    status: Literal["SUCCEEDED", "FAILED"]
    failure_reason: str | None = None


class WebhookResponse(BaseModel):
    event_id: str
    duplicate: bool
    payment_status: str
    booking_status: str | None = None
    detail: str | None = None
