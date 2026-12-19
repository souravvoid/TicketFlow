"""Booking confirmation, cancellation and payment-webhook finalisation.

Crash-safety design (Redis and PostgreSQL do not share a transaction):
1. Verify Redis locks still carry OUR owner token (fail closed if Redis down).
2. Charge the mock provider; payment row commits on its own.
3. One PostgreSQL transaction flips booking CONFIRMED, inserts BookingSeat
   rows (partial unique index guards the invariant), consumes the hold.
4. Only after that commit: release locks (owner-checked) and publish events.
If we crash between 3 and 4, locks expire by TTL while PostgreSQL already
says CONFIRMED, and seat availability reads PostgreSQL first. Correct.
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.core.errors import ApiError, conflict, forbidden, not_found, validation_error
from app.core.redis import SeatLockService, SeatLockUnavailable
from app.models.booking import Booking, BookingSeat, BookingSeatState, BookingStatus, HoldStatus, SeatHold
from app.models.catalog import Seat, Show
from app.models.payment import Payment, PaymentStatus
from app.schemas.booking import WebhookPayload
from app.services import payment_service
from app.services.event_service import EventService
from app.services.hold_service import RedisUnavailableError, expire_hold_if_needed, get_hold_or_404
from app.services.seat_service import as_utc, confirmed_labels, screen_seats, utcnow

log = logging.getLogger(__name__)

ALLOWED_BOOKING_TRANSITIONS: dict[str, set[str]] = {
    BookingStatus.PENDING_PAYMENT.value: {
        BookingStatus.CONFIRMED.value,
        BookingStatus.PAYMENT_FAILED.value,
        BookingStatus.EXPIRED.value,
        BookingStatus.CANCELLED.value,
    },
    BookingStatus.PAYMENT_FAILED.value: {
        BookingStatus.PENDING_PAYMENT.value,
        BookingStatus.EXPIRED.value,
        BookingStatus.CANCELLED.value,
    },
    BookingStatus.CONFIRMED.value: {BookingStatus.CANCELLED.value},
    BookingStatus.EXPIRED.value: set(),
    BookingStatus.CANCELLED.value: set(),
}


def can_transition(current: str, target: str) -> bool:
    return target in ALLOWED_BOOKING_TRANSITIONS.get(current, set())


def assert_transition(current: str, target: str) -> None:
    if current != target and not can_transition(current, target):
        raise conflict("INVALID_STATE_TRANSITION", f"Booking cannot move from {current} to {target}.")


async def booking_by_hold(db: AsyncSession, hold_id: uuid.UUID) -> Booking | None:
    result = await db.execute(select(Booking).where(Booking.hold_id == hold_id))
    return result.scalar_one_or_none()


async def _validate_hold_for_checkout(
    db: AsyncSession,
    locks: SeatLockService,
    events: EventService,
    *,
    user_id: str,
    hold: SeatHold,
) -> list[Seat]:
    if hold.user_id != user_id:
        raise forbidden("Hold belongs to another user.")
    if hold.status == HoldStatus.CONSUMED.value:
        raise conflict("HOLD_CONSUMED", "Hold was already used for a booking.")
    if hold.status != HoldStatus.ACTIVE.value:
        raise conflict("HOLD_NOT_ACTIVE", f"Hold is {hold.status}.")
    if await expire_hold_if_needed(db, hold, events):
        raise ApiError(410, "HOLD_EXPIRED", "Hold has expired.")
    if as_utc(hold.expires_at) <= utcnow():
        hold.status = HoldStatus.EXPIRED.value
        await db.commit()
        raise ApiError(410, "HOLD_EXPIRED", "Hold has expired.")
    try:
        owned = await locks.verify(str(hold.show_id), list(hold.seat_labels), hold.owner_token)
    except SeatLockUnavailable as exc:
        raise RedisUnavailableError() from exc
    if not owned:
        raise conflict("HOLD_NOT_OWNED", "Seat locks no longer belong to this hold (expired or released).")
    show = await db.get(Show, hold.show_id)
    seats = await screen_seats(db, show.screen_id)
    by_label = {seat.label: seat for seat in seats}
    missing = [label for label in hold.seat_labels if label not in by_label]
    if missing:
        raise validation_error("SEAT_NOT_FOUND", f"Seats no longer exist for show: {', '.join(missing)}.")
    already = await confirmed_labels(db, hold.show_id)
    taken = [label for label in hold.seat_labels if label in already]
    if taken:
        raise conflict("SEAT_UNAVAILABLE", f"Seats already booked: {', '.join(taken)}.")
    return [by_label[label] for label in hold.seat_labels]


async def _get_or_create_booking(
    db: AsyncSession, *, hold: SeatHold, show: Show, idempotency_key: str | None
) -> Booking:
    existing = await booking_by_hold(db, hold.id)
    if existing is not None:
        if existing.status == BookingStatus.CONFIRMED.value:
            return existing
        assert_transition(existing.status, BookingStatus.PENDING_PAYMENT.value) if existing.status != BookingStatus.PENDING_PAYMENT.value else None
        existing.status = BookingStatus.PENDING_PAYMENT.value
        existing.failure_reason = None
        if idempotency_key and not existing.idempotency_key:
            existing.idempotency_key = idempotency_key
        await db.commit()
        await db.refresh(existing)
        return existing
    booking = Booking(
        show_id=hold.show_id,
        user_id=hold.user_id,
        hold_id=hold.id,
        status=BookingStatus.PENDING_PAYMENT.value,
        total_amount_cents=show.price_cents * len(hold.seat_labels),
        currency=show.currency,
        idempotency_key=idempotency_key,
    )
    db.add(booking)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await booking_by_hold(db, hold.id)
        if existing is None:
            raise
        return existing
    await db.refresh(booking)
    return booking


def _finalize_in_tx(db: AsyncSession, booking: Booking, hold: SeatHold, seats: list[Seat]) -> None:
    """Mutate + flush only. Caller commits, or rolls back and compensates."""
    assert_transition(booking.status, BookingStatus.CONFIRMED.value)
    booking.status = BookingStatus.CONFIRMED.value
    booking.failure_reason = None
    hold.status = HoldStatus.CONSUMED.value
    for seat in seats:
        db.add(
            BookingSeat(
                booking_id=booking.id,
                show_id=booking.show_id,
                seat_id=seat.id,
                seat_label=seat.label,
                state=BookingSeatState.CONFIRMED.value,
            )
        )


async def _release_locks_quietly(
    locks: SeatLockService, show_id: str, seat_labels: list[str], owner_token: str
) -> None:
    # Primitive values only: after a rollback, ORM attributes may be expired
    # and touching them outside a greenlet raises MissingGreenlet.
    try:
        await locks.release(show_id, seat_labels, owner_token)
    except SeatLockUnavailable:
        log.warning("lock release deferred to TTL show=%s", show_id)


async def _publish_confirmed(events: EventService, show_id: str, seat_labels: list[str]) -> None:
    for label in seat_labels:
        await events.publish(show_id, "seat.confirmed", label)


async def _compensate_seat_conflict(
    db: AsyncSession, booking_id: uuid.UUID, payment_id: uuid.UUID, detail: str
) -> None:
    """Payment succeeded but seats are gone: refund (mock) and fail the booking.

    Re-fetch rows after the rollback. If a winning transaction already
    CONFIRMED this booking, refund only this attempt's payment and never
    downgrade the winner's booking.
    """
    fresh_payment = await db.get(Payment, payment_id)
    fresh_booking = await db.get(Booking, booking_id)
    if fresh_payment is not None:
        fresh_payment.status = PaymentStatus.REFUNDED.value
        fresh_payment.failure_reason = detail
    if fresh_booking is not None and fresh_booking.status != BookingStatus.CONFIRMED.value:
        fresh_booking.status = BookingStatus.PAYMENT_FAILED.value
        fresh_booking.failure_reason = detail
    await db.commit()


async def _process_and_finalize(
    db: AsyncSession,
    locks: SeatLockService,
    events: EventService,
    *,
    booking: Booking,
    hold: SeatHold,
    seats: list[Seat],
    scenario: str,
    payment_idempotency_key: str | None,
    settings: Settings,
) -> Payment:
    """Charge mock provider, then finalise or compensate. Raises ApiError on
    failure/timeout/conflict after committing the appropriate state."""
    payment = await payment_service.create_payment_attempt(
        db,
        booking_id=booking.id,
        hold_id=hold.id,
        amount_cents=booking.total_amount_cents,
        currency=booking.currency,
        idempotency_key=payment_idempotency_key,
    )
    if payment.status == PaymentStatus.PENDING.value and payment.failure_reason != "provider_timeout":
        await payment_service.apply_mock_scenario(db, payment, scenario)
    # Replay of an already-decided attempt: act on its stored outcome.
    if payment.status == PaymentStatus.FAILED.value:
        booking.status = BookingStatus.PAYMENT_FAILED.value
        booking.failure_reason = payment.failure_reason
        await db.commit()
        raise ApiError(402, "PAYMENT_FAILED", "Payment failed. Your seats are still held; retry payment.")
    if payment.status == PaymentStatus.PENDING.value:
        raise ApiError(202, "PAYMENT_PENDING", "Payment outcome unknown (timeout). Seats remain held; await webhook.")

    # SUCCEEDED: finalise in one DB transaction. Lock the booking row first so
    # concurrent duplicate confirms of the same hold serialise here; the
    # partial unique index is the last line of defence across different holds.
    booking_id, payment_id = booking.id, payment.id
    show_id_str, labels, token = str(hold.show_id), list(hold.seat_labels), hold.owner_token
    locked = await db.scalar(
        select(Booking).where(Booking.id == booking_id).with_for_update().execution_options(populate_existing=True)
    )
    if locked is not None:
        booking = locked
    if booking.status == BookingStatus.CONFIRMED.value:
        payment.status = PaymentStatus.REFUNDED.value
        payment.failure_reason = "duplicate_confirm_after_success"
        await db.commit()
        raise conflict("SEAT_CONFLICT", "Booking already confirmed; duplicate payment refunded.")
    try:
        _finalize_in_tx(db, booking, hold, seats)
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        await _compensate_seat_conflict(db, booking_id, payment_id, "seat_conflict_after_payment")
        await _release_locks_quietly(locks, show_id_str, labels, token)
        log.warning("seat conflict compensated booking=%s err=%s", booking_id, exc)
        raise conflict("SEAT_CONFLICT", "Seats were booked by another user; payment refunded.") from exc
    await _release_locks_quietly(locks, show_id_str, labels, token)
    await _publish_confirmed(events, show_id_str, labels)
    return payment


async def confirm_booking(
    db: AsyncSession,
    locks: SeatLockService,
    events: EventService,
    settings: Settings,
    *,
    user_id: str,
    hold_id: uuid.UUID,
    idempotency_key: str | None = None,
    scenario: str = "success",
    request_hash: str | None = None,
) -> Booking:
    if request_hash is None:
        request_hash = payment_service.request_hash(
            {"hold_id": str(hold_id), "payment_scenario": scenario}
        )
    if idempotency_key:
        record = await payment_service.get_idempotency(db, "booking_confirm", idempotency_key, user_id)
        payment_service.assert_same_payload(record, request_hash)
        if record is not None and record.resource_id:
            existing = await db.get(Booking, uuid.UUID(record.resource_id))
            if existing is not None:
                return existing
    hold = await get_hold_or_404(db, hold_id)
    existing_for_hold = await booking_by_hold(db, hold.id) if hold.status == HoldStatus.CONSUMED.value else None
    if existing_for_hold is not None:
        if existing_for_hold.user_id != user_id:
            raise forbidden("Hold belongs to another user.")
        return existing_for_hold  # duplicate confirm of the same hold

    seats = await _validate_hold_for_checkout(db, locks, events, user_id=user_id, hold=hold)
    show = await db.get(Show, hold.show_id)
    booking = await _get_or_create_booking(db, hold=hold, show=show, idempotency_key=idempotency_key)
    if booking.status == BookingStatus.CONFIRMED.value:
        return booking
    payment_key = f"confirm:{user_id}:{idempotency_key}" if idempotency_key else None
    await _process_and_finalize(
        db, locks, events, booking=booking, hold=hold, seats=seats,
        scenario=scenario, payment_idempotency_key=payment_key, settings=settings,
    )
    if idempotency_key:
        record = await payment_service.record_idempotency(
            db, scope="booking_confirm", key=idempotency_key, user_id=user_id,
            resource_type="booking", resource_id=str(booking.id), response_status=201,
            request_hash=request_hash,
        )
        payment_service.assert_same_payload(record, request_hash)
    await db.refresh(booking)
    return booking


async def create_payment(
    db: AsyncSession,
    locks: SeatLockService,
    events: EventService,
    settings: Settings,
    *,
    user_id: str,
    booking_id: uuid.UUID | None,
    hold_id: uuid.UUID | None,
    amount_cents: int | None,
    currency: str,
    scenario: str,
    idempotency_key: str | None,
    request_hash: str | None = None,
) -> Payment:
    """POST /payments. With a booking/hold it drives the same finalise path as
    confirm; standalone (amount only) it records a provider attempt only."""
    if request_hash is None:
        request_hash = payment_service.request_hash(
            {
                "booking_id": str(booking_id) if booking_id is not None else None,
                "hold_id": str(hold_id) if hold_id is not None else None,
                "amount_cents": amount_cents,
                "currency": currency,
                "payment_scenario": scenario,
            }
        )

    async def finish(payment: Payment) -> Payment:
        if not idempotency_key:
            return payment
        payment_id = str(payment.id)  # capture before a possible rollback expires attributes
        record = await payment_service.record_idempotency(
            db, scope="payment", key=idempotency_key, user_id=user_id,
            resource_type="payment", resource_id=payment_id, response_status=201,
            request_hash=request_hash,
        )
        payment_service.assert_same_payload(record, request_hash)
        if record is not None and record.resource_id and record.resource_id != payment_id:
            # A concurrent request with the same key won; return its payment.
            winner = await db.get(Payment, uuid.UUID(record.resource_id))
            if winner is not None:
                await db.refresh(winner)
                return winner
        await db.refresh(payment)
        return payment

    if idempotency_key:
        record = await payment_service.get_idempotency(db, "payment", idempotency_key, user_id)
        payment_service.assert_same_payload(record, request_hash)
        if record is not None and record.resource_id:
            existing = await db.get(Payment, uuid.UUID(record.resource_id))
            if existing is not None:
                return existing
    booking: Booking | None = None
    hold: SeatHold | None = None
    seats: list[Seat] = []
    if booking_id is not None:
        booking = await db.get(Booking, booking_id)
        if booking is None:
            raise not_found("Booking")
        if booking.user_id != user_id:
            raise forbidden("Booking belongs to another user.")
        if amount_cents is not None and amount_cents != booking.total_amount_cents:
            raise validation_error("AMOUNT_MISMATCH", "Amount does not match booking total.")
        if booking.hold_id is not None:
            hold = await db.get(SeatHold, booking.hold_id)
            if hold is not None and booking.status != BookingStatus.CONFIRMED.value:
                seats = await _validate_hold_for_checkout(db, locks, events, user_id=user_id, hold=hold)
    elif hold_id is not None:
        hold = await get_hold_or_404(db, hold_id)
        seats = await _validate_hold_for_checkout(db, locks, events, user_id=user_id, hold=hold)
        show = await db.get(Show, hold.show_id)
        booking = await _get_or_create_booking(db, hold=hold, show=show, idempotency_key=None)
    else:
        if amount_cents is None:
            raise validation_error("AMOUNT_REQUIRED", "amount_cents is required without booking_id or hold_id.")
        booking = None

    amount = amount_cents if amount_cents is not None else booking.total_amount_cents
    payment_key = payment_service.scoped_payment_key(user_id, idempotency_key) if idempotency_key else None
    payment = await payment_service.create_payment_attempt(
        db, booking_id=booking.id if booking else None, hold_id=hold.id if hold else None,
        amount_cents=amount, currency=currency, idempotency_key=payment_key,
    )
    if payment.status == PaymentStatus.PENDING.value and payment.failure_reason != "provider_timeout":
        await payment_service.apply_mock_scenario(db, payment, scenario)
    if booking is None:
        return await finish(payment)
    if payment.status == PaymentStatus.FAILED.value:
        if booking.status == BookingStatus.PENDING_PAYMENT.value:
            booking.status = BookingStatus.PAYMENT_FAILED.value
            booking.failure_reason = payment.failure_reason
            await db.commit()
            await db.refresh(payment)
        return await finish(payment)
    if payment.status == PaymentStatus.PENDING.value:
        return await finish(payment)
    if booking.status == BookingStatus.CONFIRMED.value or hold is None:
        return await finish(payment)
    # Paid booking awaiting finalisation (e.g. retry after timeout scenario).
    booking_id, payment_id = booking.id, payment.id
    show_id_str, labels, token = str(hold.show_id), list(hold.seat_labels), hold.owner_token
    try:
        _finalize_in_tx(db, booking, hold, seats)
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        await _compensate_seat_conflict(db, booking_id, payment_id, "seat_conflict_after_payment")
        await _release_locks_quietly(locks, show_id_str, labels, token)
        raise conflict("SEAT_CONFLICT", "Seats were booked by another user; payment refunded.") from exc
    await _release_locks_quietly(locks, show_id_str, labels, token)
    await _publish_confirmed(events, show_id_str, labels)
    await db.refresh(payment)
    return await finish(payment)


async def cancel_booking(
    db: AsyncSession, locks: SeatLockService, events: EventService, *, user_id: str, booking_id: uuid.UUID
) -> Booking:
    result = await db.execute(
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.seats), selectinload(Booking.payments))
    )
    booking = result.scalar_one_or_none()
    if booking is None:
        raise not_found("Booking")
    if booking.user_id != user_id:
        raise forbidden("Booking belongs to another user.")
    if booking.status == BookingStatus.CANCELLED.value:
        return booking  # idempotent
    assert_transition(booking.status, BookingStatus.CANCELLED.value)
    was_confirmed = booking.status == BookingStatus.CONFIRMED.value
    labels = [seat.seat_label for seat in booking.seats]
    if was_confirmed:
        for seat in booking.seats:
            seat.state = BookingSeatState.CANCELLED.value  # frees the partial-index slot
        for payment in booking.payments:
            if payment.status == PaymentStatus.SUCCEEDED.value:
                payment.status = PaymentStatus.REFUNDED.value
                payment.failure_reason = "booking_cancelled_refund"
    booking.status = BookingStatus.CANCELLED.value
    await db.commit()
    await db.refresh(booking)
    hold = await db.get(SeatHold, booking.hold_id) if booking.hold_id else None
    if hold is not None and hold.status == HoldStatus.ACTIVE.value:
        await _release_locks_quietly(locks, str(hold.show_id), list(hold.seat_labels), hold.owner_token)
        hold.status = HoldStatus.RELEASED.value
        await db.commit()
    for label in labels:
        await events.publish(booking.show_id, "seat.released", label)
    return booking


def _webhook_result(payment: Payment, booking: Booking | None, duplicate: bool, detail: str | None) -> dict:
    return {
        "event_id": "",
        "duplicate": duplicate,
        "payment_status": payment.status,
        "booking_status": booking.status if booking else None,
        "detail": detail,
    }


async def handle_payment_webhook(
    db: AsyncSession, locks: SeatLockService, events: EventService, settings: Settings, payload: WebhookPayload
) -> dict:
    """Apply a verified provider webhook exactly once.

    Success alone never confirms a booking: hold validity and lock ownership
    are re-checked. A late success after expiry triggers compensation
    (payment REFUNDED, booking EXPIRED) and is recorded, never dropped.
    """
    seen = await payment_service.get_webhook_record(db, payload.event_id)
    if seen is not None:
        payment = await db.get(Payment, uuid.UUID(seen.resource_id)) if seen.resource_id else None
        booking = await db.get(Booking, payment.booking_id) if payment and payment.booking_id else None
        result = _webhook_result(payment, booking, True, "duplicate_event") if payment else {
            "event_id": payload.event_id, "duplicate": True, "payment_status": "UNKNOWN",
            "booking_status": None, "detail": "duplicate_event",
        }
        result["event_id"] = payload.event_id
        return result

    payment: Payment | None = None
    if payload.payment_id is not None:
        payment = await db.get(Payment, payload.payment_id)
    if payment is None and payload.provider_ref:
        result_q = await db.execute(select(Payment).where(Payment.provider_ref == payload.provider_ref))
        payment = result_q.scalar_one_or_none()
    if payment is None:
        raise not_found("Payment")
    booking = await db.get(Booking, payment.booking_id) if payment.booking_id else None

    async def record(detail: str | None) -> None:
        await payment_service.record_idempotency(
            db, scope="webhook", key=payload.event_id, user_id="",
            provider_event_id=payload.event_id, resource_type="payment",
            resource_id=str(payment.id), response_status=200, detail=detail,
        )

    if payment.status == payload.status or payment.status == PaymentStatus.REFUNDED.value:
        await record("already_applied")
        result = _webhook_result(payment, booking, False, "already_applied")
        result["event_id"] = payload.event_id
        return result

    if payload.status == "FAILED":
        payment.status = PaymentStatus.FAILED.value
        payment.failure_reason = payload.failure_reason or "provider_failed"
        if booking is not None and booking.status == BookingStatus.PENDING_PAYMENT.value:
            booking.status = BookingStatus.PAYMENT_FAILED.value
            booking.failure_reason = payment.failure_reason
        await record(None)  # commits payment+booking+record together below via flush order
        await db.commit()
        result = _webhook_result(payment, booking, False, None)
        result["event_id"] = payload.event_id
        return result

    # SUCCEEDED ------------------------------------------------------------
    payment.status = PaymentStatus.SUCCEEDED.value
    payment.failure_reason = None
    if booking is None:
        await record(None)
        await db.commit()
        result = _webhook_result(payment, None, False, None)
        result["event_id"] = payload.event_id
        return result
    # Serialise concurrent deliveries for the same booking on its row lock.
    locked = await db.scalar(
        select(Booking).where(Booking.id == booking.id).with_for_update().execution_options(populate_existing=True)
    )
    if locked is not None:
        booking = locked
    if booking.status == BookingStatus.CONFIRMED.value:
        payment_status, booking_status = payment.status, booking.status
        await record("booking_already_confirmed")  # may rollback on duplicate-event race
        await db.commit()
        return {
            "event_id": payload.event_id, "duplicate": False,
            "payment_status": payment_status, "booking_status": booking_status,
            "detail": "booking_already_confirmed",
        }

    hold = await db.get(SeatHold, booking.hold_id) if booking.hold_id else None
    detail: str | None = None
    seats: list[Seat] = []
    can_confirm = True
    if hold is None:
        can_confirm, detail = False, "no_hold"
    elif hold.status != HoldStatus.ACTIVE.value or as_utc(hold.expires_at) <= utcnow():
        can_confirm, detail = False, "hold_expired"
    else:
        try:
            owned = await locks.verify(str(hold.show_id), list(hold.seat_labels), hold.owner_token)
        except SeatLockUnavailable:
            # Never lose the event, never confirm blind: keep payment SUCCEEDED,
            # booking PENDING_PAYMENT, webhook recorded for reconciliation.
            await record("reconciliation_required_redis_unavailable")
            await db.commit()
            result = _webhook_result(payment, booking, False, "reconciliation_required")
            result["event_id"] = payload.event_id
            return result
        if not owned:
            can_confirm, detail = False, "hold_not_owned"
        else:
            show = await db.get(Show, hold.show_id)
            all_seats = await screen_seats(db, show.screen_id)
            by_label = {seat.label: seat for seat in all_seats}
            seats = [by_label[label] for label in hold.seat_labels if label in by_label]
            already = await confirmed_labels(db, hold.show_id)
            if any(label in already for label in hold.seat_labels):
                can_confirm, detail = False, "seat_conflict"

    if not can_confirm:
        # Compensation: money (mock) goes back automatically, state is explicit.
        payment.status = PaymentStatus.REFUNDED.value
        payment.failure_reason = f"late_or_invalid_success:{detail}"
        booking.failure_reason = f"late_or_invalid_success:{detail}"
        booking.status = (
            BookingStatus.EXPIRED.value if detail in {"hold_expired", "hold_not_owned", "no_hold"}
            else BookingStatus.PAYMENT_FAILED.value
        )
        await record(detail)
        await db.commit()
        if hold is not None and booking.status == BookingStatus.EXPIRED.value:
            hold.status = HoldStatus.EXPIRED.value
            await db.commit()
            for label in hold.seat_labels:
                await events.publish(hold.show_id, "seat.expired", label)
        result = _webhook_result(payment, booking, False, detail)
        result["event_id"] = payload.event_id
        return result

    try:
        _finalize_in_tx(db, booking, hold, seats)
        # Add the dedupe row in this same transaction (record_idempotency commits).
        db.add(IdempotencyRecordRow(payload.event_id, str(payment.id)))
        await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        payment = await db.get(Payment, payment.id)
        booking = await db.get(Booking, booking.id)
        hold = await db.get(SeatHold, hold.id)
        if booking.status == BookingStatus.CONFIRMED.value:
            # A concurrent delivery won. This payment row is the winner's too:
            # leave payment and booking untouched, just record the event.
            payment_status, booking_status, payment_id_str = payment.status, booking.status, str(payment.id)
            await payment_service.record_idempotency(
                db, scope="webhook", key=payload.event_id, user_id="",
                provider_event_id=payload.event_id, resource_type="payment",
                resource_id=payment_id_str, response_status=200, detail="booking_already_confirmed",
            )
            return {
                "event_id": payload.event_id, "duplicate": False,
                "payment_status": payment_status, "booking_status": booking_status,
                "detail": "booking_already_confirmed",
            }
        payment.status = PaymentStatus.REFUNDED.value
        payment.failure_reason = "seat_conflict_after_payment"
        booking.status = BookingStatus.PAYMENT_FAILED.value
        booking.failure_reason = "seat_conflict_after_payment"
        await db.commit()
        await payment_service.record_idempotency(
            db, scope="webhook", key=payload.event_id, user_id="",
            provider_event_id=payload.event_id, resource_type="payment",
            resource_id=str(payment.id), response_status=200, detail="seat_conflict",
        )
        await _release_locks_quietly(locks, str(hold.show_id), list(hold.seat_labels), hold.owner_token)
        result = _webhook_result(payment, booking, False, "seat_conflict")
        result["event_id"] = payload.event_id
        return result

    await _release_locks_quietly(locks, str(hold.show_id), list(hold.seat_labels), hold.owner_token)
    await _publish_confirmed(events, str(hold.show_id), list(hold.seat_labels))
    result = _webhook_result(payment, booking, False, None)
    result["event_id"] = payload.event_id
    return result


def IdempotencyRecordRow(event_id: str, payment_id: str):
    from app.models.payment import IdempotencyRecord

    return IdempotencyRecord(
        scope="webhook", key=event_id, user_id="", provider_event_id=event_id,
        resource_type="payment", resource_id=payment_id, response_status=200,
    )
