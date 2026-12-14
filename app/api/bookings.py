import uuid

from fastapi import APIRouter, Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import get_current_user_id, get_event_service, get_lock_service_dep, get_settings_dep
from app.core.config import Settings
from app.core.database import get_db
from app.core.errors import not_found
from app.core.redis import SeatLockService
from app.models.booking import Booking
from app.schemas.booking import BookingConfirmRequest, BookingOut, BookingSeatOut
from app.services import booking_service
from app.services.event_service import EventService

router = APIRouter(prefix="/bookings", tags=["bookings"])


async def load_booking(db: AsyncSession, booking_id: uuid.UUID) -> Booking:
    result = await db.execute(
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.seats), selectinload(Booking.payments))
    )
    booking = result.scalar_one_or_none()
    if booking is None:
        raise not_found("Booking")
    booking.seats = sorted(booking.seats, key=lambda seat: seat.seat_label)
    return booking


def to_out(booking: Booking) -> BookingOut:
    return BookingOut(
        id=booking.id,
        show_id=booking.show_id,
        user_id=booking.user_id,
        hold_id=booking.hold_id,
        status=booking.status,
        total_amount_cents=booking.total_amount_cents,
        currency=booking.currency,
        failure_reason=booking.failure_reason,
        seats=[BookingSeatOut(seat_label=seat.seat_label, state=seat.state) for seat in booking.seats],
    )


@router.post("/confirm", response_model=BookingOut, status_code=201)
async def confirm_booking_endpoint(
    payload: BookingConfirmRequest,
    user_id: str = Depends(get_current_user_id),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
    settings: Settings = Depends(get_settings_dep),
):
    booking = await booking_service.confirm_booking(
        db, locks, events, settings,
        user_id=user_id, hold_id=payload.hold_id,
        idempotency_key=idempotency_key, scenario=payload.payment_scenario,
    )
    return to_out(await load_booking(db, booking.id))


@router.get("/{booking_id}", response_model=BookingOut)
async def get_booking_endpoint(
    booking_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    booking = await load_booking(db, booking_id)
    if booking.user_id != user_id:
        from app.core.errors import forbidden

        raise forbidden("Booking belongs to another user.")
    return to_out(booking)


@router.post("/{booking_id}/cancel", response_model=BookingOut)
async def cancel_booking_endpoint(
    booking_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
):
    booking = await booking_service.cancel_booking(db, locks, events, user_id=user_id, booking_id=booking_id)
    return to_out(await load_booking(db, booking.id))
