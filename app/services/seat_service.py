import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError, not_found
from app.core.redis import SeatLockService, SeatLockUnavailable
from app.models.booking import BookingSeat, BookingSeatState
from app.models.catalog import Seat, Show


def utcnow() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def get_show_or_404(db: AsyncSession, show_id: uuid.UUID) -> Show:
    show = await db.get(Show, show_id)
    if show is None:
        raise not_found("Show")
    return show


async def screen_seats(db: AsyncSession, screen_id: uuid.UUID) -> list[Seat]:
    result = await db.execute(
        select(Seat).where(Seat.screen_id == screen_id).order_by(Seat.row_label, Seat.seat_number)
    )
    return list(result.scalars().all())


async def confirmed_labels(db: AsyncSession, show_id: uuid.UUID) -> set[str]:
    result = await db.execute(
        select(BookingSeat.seat_label).where(
            BookingSeat.show_id == show_id, BookingSeat.state == BookingSeatState.CONFIRMED.value
        )
    )
    return set(result.scalars().all())


async def list_show_seats(db: AsyncSession, locks: SeatLockService, show_id: uuid.UUID) -> dict:
    show = await get_show_or_404(db, show_id)
    seats = await screen_seats(db, show.screen_id)
    confirmed = await confirmed_labels(db, show.id)
    labels = [seat.label for seat in seats]
    try:
        lock_states = await locks.seat_states(show.id, labels)
    except SeatLockUnavailable as exc:
        raise ApiError(503, "REDIS_UNAVAILABLE", "Seat availability is temporarily unavailable.") from exc

    now = utcnow()
    out = []
    for seat in seats:
        if seat.label in confirmed:
            status, expires_at = "CONFIRMED", None
        else:
            owner, ttl = lock_states.get(seat.label, (None, -2))
            if owner is not None and ttl > 0:
                status = "HELD"
                from datetime import timedelta

                expires_at = now + timedelta(seconds=ttl)
            elif owner is not None:
                status = "HELD"
                expires_at = None
            else:
                status, expires_at = "AVAILABLE", None
        out.append(
            {
                "label": seat.label,
                "row_label": seat.row_label,
                "seat_number": seat.seat_number,
                "seat_type": seat.seat_type,
                "status": status,
                "expires_at": expires_at,
            }
        )
    return {"show_id": show.id, "seats": out}
