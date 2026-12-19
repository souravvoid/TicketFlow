import uuid
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ApiError, conflict, forbidden, not_found, validation_error
from app.core.redis import SeatLockService, SeatLockUnavailable
from app.models.booking import HoldStatus, SeatHold
from app.services.event_service import EventService
from app.services.seat_service import as_utc, confirmed_labels, get_show_or_404, screen_seats, utcnow


class RedisUnavailableError(ApiError):
    def __init__(self):
        super().__init__(503, "REDIS_UNAVAILABLE", "Seat reservation is temporarily unavailable. Try again later.")


async def expire_hold_if_needed(db: AsyncSession, hold: SeatHold, events: EventService) -> bool:
    """Lazy expiry: an ACTIVE hold past expires_at becomes EXPIRED once touched."""
    if hold.status == HoldStatus.ACTIVE.value and as_utc(hold.expires_at) <= utcnow():
        hold.status = HoldStatus.EXPIRED.value
        await db.commit()
        for label in hold.seat_labels:
            await events.publish(hold.show_id, "seat.expired", label)
        return True
    return False


async def create_hold(
    db: AsyncSession,
    locks: SeatLockService,
    events: EventService,
    settings: Settings,
    *,
    user_id: str,
    show_id: uuid.UUID,
    seat_labels: list[str],
) -> SeatHold:
    show = await get_show_or_404(db, show_id)
    if len(seat_labels) > settings.max_seats_per_user:
        raise validation_error(
            "TOO_MANY_SEATS", f"Maximum {settings.max_seats_per_user} seats per user."
        )
    seats = await screen_seats(db, show.screen_id)
    by_label = {seat.label: seat for seat in seats}
    missing = [label for label in seat_labels if label not in by_label]
    if missing:
        raise validation_error("SEAT_NOT_FOUND", f"Seats do not belong to this show: {', '.join(missing)}.")

    already = await confirmed_labels(db, show.id)
    taken = [label for label in seat_labels if label in already]
    if taken:
        raise conflict("SEAT_UNAVAILABLE", f"Seats already booked: {', '.join(taken)}.")

    hold_id = uuid.uuid4()
    owner_token = uuid.uuid4().hex
    try:
        acquired = await locks.acquire(str(show.id), seat_labels, owner_token)
    except SeatLockUnavailable as exc:
        raise RedisUnavailableError() from exc
    if not acquired:
        raise conflict("SEAT_UNAVAILABLE", "One or more requested seats are unavailable.")

    expires_at = utcnow() + timedelta(seconds=settings.hold_ttl_seconds)
    hold = SeatHold(
        id=hold_id,
        show_id=show.id,
        user_id=user_id,
        seat_labels=list(seat_labels),
        owner_token=owner_token,
        status=HoldStatus.ACTIVE.value,
        expires_at=expires_at,
    )
    try:
        db.add(hold)
        await db.commit()
        await db.refresh(hold)
    except Exception:
        await db.rollback()
        try:
            await locks.release(str(show.id), seat_labels, owner_token)
        except SeatLockUnavailable:
            pass  # locks carry a TTL and expire on their own
        raise

    for label in seat_labels:
        await events.publish(show.id, "seat.held", label, expires_at=expires_at)
    return hold


async def get_hold_or_404(db: AsyncSession, hold_id: uuid.UUID) -> SeatHold:
    hold = await db.get(SeatHold, hold_id)
    if hold is None:
        raise not_found("Hold")
    return hold


async def get_hold(
    db: AsyncSession, locks: SeatLockService, events: EventService, *, user_id: str, hold_id: uuid.UUID
) -> tuple[SeatHold, int | None]:
    hold = await get_hold_or_404(db, hold_id)
    if hold.user_id != user_id:
        raise forbidden("Hold belongs to another user.")
    await expire_hold_if_needed(db, hold, events)
    remaining: int | None = None
    if hold.status == HoldStatus.ACTIVE.value:
        remaining = max(0, int((as_utc(hold.expires_at) - utcnow()).total_seconds()))
        try:
            states = await locks.seat_states(str(hold.show_id), list(hold.seat_labels))
            ttls = [ttl for _, ttl in states.values() if ttl > 0]
            if ttls:
                remaining = min(ttls)  # Redis TTL is the source of truth, not the client
        except SeatLockUnavailable:
            pass
    return hold, remaining


async def release_hold(
    db: AsyncSession, locks: SeatLockService, events: EventService, *, user_id: str, hold_id: uuid.UUID
) -> SeatHold:
    hold = await get_hold_or_404(db, hold_id)
    if hold.user_id != user_id:
        raise forbidden("Hold belongs to another user.")
    await expire_hold_if_needed(db, hold, events)
    if hold.status != HoldStatus.ACTIVE.value:
        return hold  # idempotent: RELEASED / EXPIRED / CONSUMED nothing to do
    try:
        await locks.release(str(hold.show_id), list(hold.seat_labels), hold.owner_token)
    except SeatLockUnavailable as exc:
        raise RedisUnavailableError() from exc
    hold.status = HoldStatus.RELEASED.value
    await db.commit()
    await db.refresh(hold)
    for label in hold.seat_labels:
        await events.publish(hold.show_id, "seat.released", label)
    return hold


async def expire_stale_holds(db: AsyncSession, events: EventService, limit: int = 100) -> int:
    """Background sweeper body (one task, see app.main lifespan)."""
    result = await db.execute(
        select(SeatHold)
        .where(SeatHold.status == HoldStatus.ACTIVE.value, SeatHold.expires_at <= utcnow())
        .limit(limit)
    )
    holds = list(result.scalars().all())
    for hold in holds:
        hold.status = HoldStatus.EXPIRED.value
    if holds:
        await db.commit()
        for hold in holds:
            for label in hold.seat_labels:
                await events.publish(hold.show_id, "seat.expired", label)
    return len(holds)


async def reconcile_stale_holds(
    db: AsyncSession, locks: SeatLockService, events: EventService, limit: int = 100
) -> int:
    """Expire ACTIVE rows whose Redis locks are gone or whose DB TTL has passed.

    Uses FOR UPDATE SKIP LOCKED so multiple workers or repeated runs cannot
    process the same row. Locks are only released after ownership is proven by
    the Lua token check, so another user's lock is never touched. State is
    committed before side effects; a commit failure leaves the row ACTIVE for
    the next run.
    """
    result = await db.execute(
        select(SeatHold)
        .where(SeatHold.status == HoldStatus.ACTIVE.value)
        .order_by(SeatHold.expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    holds = list(result.scalars().all())
    now = utcnow()
    to_expire: list[tuple[SeatHold, bool]] = []
    for hold in holds:
        db_expired = as_utc(hold.expires_at) <= now
        try:
            owned = await locks.verify(str(hold.show_id), list(hold.seat_labels), hold.owner_token)
        except SeatLockUnavailable:
            continue  # Redis down: cannot prove loss, leave the hold ACTIVE
        if not db_expired and owned:
            continue  # valid active hold, preserve it
        to_expire.append((hold, db_expired and owned))

    if not to_expire:
        return 0
    try:
        for hold, _ in to_expire:
            hold.status = HoldStatus.EXPIRED.value
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    for hold, release in to_expire:
        if release:
            try:
                await locks.release(str(hold.show_id), list(hold.seat_labels), hold.owner_token)
            except SeatLockUnavailable:
                pass  # TTL will clear the key
        for label in hold.seat_labels:
            await events.publish(hold.show_id, "seat.expired", label)
    return len(to_expire)
