"""Concurrency tests (scenarios 1-10 from the specification).

Service-level races use one session per task (as concurrent requests would);
locks and the database constraint are shared and real. Run sequentially:
    uv run pytest tests/concurrency
"""

import asyncio
import uuid

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.core.database import Base
from app.core.errors import ApiError
from app.core.redis import SeatLockService
from app.main import create_app
from app.models.booking import Booking, BookingSeat, SeatHold
from app.models.catalog import Seat
from app.models.payment import Payment
from app.schemas.booking import WebhookPayload
from app.services import booking_service, hold_service
from tests.conftest import make_show
from tests.conftest import test_settings as make_test_settings


async def assert_no_confirmed_conflicts(app) -> None:
    async with app.state.session_factory() as db:
        rows = (
            await db.execute(
                select(BookingSeat.show_id, BookingSeat.seat_id, func.count())
                .where(BookingSeat.state == "CONFIRMED")
                .group_by(BookingSeat.show_id, BookingSeat.seat_id)
                .having(func.count() > 1)
            )
        ).all()
        assert rows == [], f"confirmed_seat_conflicts detected: {rows}"


async def try_hold(app, show_id, labels, user):
    async with app.state.session_factory() as db:
        try:
            hold = await hold_service.create_hold(
                db, app.state.lock_service, app.state.event_service, app.state.settings,
                user_id=user, show_id=show_id, seat_labels=labels,
            )
            return ("ok", hold)
        except ApiError as exc:
            return ("err", exc)


async def test_01_two_users_same_seat_exactly_one_wins(clean_db, show_id):
    results = await asyncio.gather(
        try_hold(clean_db, show_id, ["A1"], "user-a"),
        try_hold(clean_db, show_id, ["A1"], "user-b"),
    )
    assert sorted(r[0] for r in results) == ["err", "ok"]
    loser = next(r[1] for r in results if r[0] == "err")
    assert loser.status_code == 409
    await assert_no_confirmed_conflicts(clean_db)


async def test_02_twenty_users_same_seat_exactly_one_wins(clean_db, show_id):
    results = await asyncio.gather(*[try_hold(clean_db, show_id, ["A1"], f"u{i}") for i in range(20)])
    oks = [r for r in results if r[0] == "ok"]
    errs = [r for r in results if r[0] == "err"]
    assert len(oks) == 1 and len(errs) == 19
    assert all(e[1].status_code == 409 for e in errs)
    async with clean_db.state.session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(SeatHold))).scalar_one() == 1


async def test_03_two_users_different_seats_both_win(clean_db, show_id):
    results = await asyncio.gather(
        try_hold(clean_db, show_id, ["A1"], "user-a"),
        try_hold(clean_db, show_id, ["A2"], "user-b"),
    )
    assert [r[0] for r in results] == ["ok", "ok"]


async def test_04_multi_seat_hold_acquires_all(clean_db, show_id):
    status, hold = await try_hold(clean_db, show_id, ["A1", "A2", "A3"], "user-a")
    assert status == "ok"
    states = await clean_db.state.lock_service.seat_states(str(show_id), ["A1", "A2", "A3"])
    assert all(owner == hold.owner_token and ttl > 0 for owner, ttl in states.values())


async def test_05_multi_seat_all_or_nothing(clean_db, show_id):
    status, _ = await try_hold(clean_db, show_id, ["A2"], "user-a")
    assert status == "ok"
    status, exc = await try_hold(clean_db, show_id, ["A1", "A2"], "user-b")
    assert status == "err" and exc.status_code == 409
    # A1 must NOT have been grabbed by the failed request; no DB hold for user-b.
    states = await clean_db.state.lock_service.seat_states(str(show_id), ["A1", "A2"])
    assert states["A1"][0] is None and states["A2"][0] is not None
    async with clean_db.state.session_factory() as db:
        rows = (await db.execute(select(SeatHold).where(SeatHold.user_id == "user-b"))).scalars().all()
        assert rows == []


@pytest_asyncio.fixture
async def short_ttl_app():
    application = create_app(make_test_settings(hold_ttl_seconds=1))
    try:
        async with application.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(
                "TRUNCATE booking_seats, payments, bookings, idempotency_records, "
                "seat_holds, shows, seats, screens, theatres, movies RESTART IDENTITY CASCADE"))
        await application.state.redis_client.flushdb()
        yield application
    finally:
        await application.state.redis_client.aclose()
        await application.state.engine.dispose()


async def test_06_expired_hold_cannot_confirm_and_seat_frees(short_ttl_app):
    show_id = await make_show(short_ttl_app.state.session_factory)
    status, hold = await try_hold(short_ttl_app, show_id, ["A1"], "user-a")
    assert status == "ok"
    await asyncio.sleep(1.3)
    async with short_ttl_app.state.session_factory() as db:
        with pytest.raises(ApiError) as raised:
            await booking_service.confirm_booking(
                db, short_ttl_app.state.lock_service, short_ttl_app.state.event_service,
                short_ttl_app.state.settings, user_id="user-a", hold_id=hold.id,
            )
    assert raised.value.code == "HOLD_EXPIRED" and raised.value.status_code == 410
    # The seat (lock expired by TTL) can be held by someone else now.
    status, _ = await try_hold(short_ttl_app, show_id, ["A1"], "user-b")
    assert status == "ok"


async def test_06b_late_webhook_success_after_expiry_is_compensated(short_ttl_app):
    show_id = await make_show(short_ttl_app.state.session_factory)
    status, hold = await try_hold(short_ttl_app, show_id, ["A1"], "user-a")
    assert status == "ok"
    async with short_ttl_app.state.session_factory() as db:
        with pytest.raises(ApiError) as raised:  # timeout scenario: payment stays PENDING
            await booking_service.confirm_booking(
                db, short_ttl_app.state.lock_service, short_ttl_app.state.event_service,
                short_ttl_app.state.settings, user_id="user-a", hold_id=hold.id, scenario="timeout",
            )
        assert raised.value.status_code == 202
        payment = (await db.execute(select(Payment))).scalar_one()
    await asyncio.sleep(1.3)
    async with short_ttl_app.state.session_factory() as db:
        result = await booking_service.handle_payment_webhook(
            db, short_ttl_app.state.lock_service, short_ttl_app.state.event_service,
            short_ttl_app.state.settings,
            WebhookPayload(event_id="evt-late-1", payment_id=payment.id, status="SUCCEEDED"),
        )
    assert result["payment_status"] == "REFUNDED" and result["booking_status"] == "EXPIRED"
    async with short_ttl_app.state.session_factory() as db:
        fresh = await db.get(Payment, payment.id)
        assert fresh.status == "REFUNDED" and "late_or_invalid_success" in fresh.failure_reason


async def test_07_concurrent_confirm_same_hold_one_booking(clean_db, show_id):
    status, hold = await try_hold(clean_db, show_id, ["A1", "A2"], "user-a")
    assert status == "ok"

    async def confirm_once():
        async with clean_db.state.session_factory() as db:
            try:
                booking = await booking_service.confirm_booking(
                    db, clean_db.state.lock_service, clean_db.state.event_service,
                    clean_db.state.settings, user_id="user-a", hold_id=hold.id,
                    idempotency_key=f"key-{uuid.uuid4().hex[:8]}",
                )
                return ("ok", booking.id)
            except ApiError as exc:
                return ("err", exc.code)

    results = await asyncio.gather(confirm_once(), confirm_once())
    async with clean_db.state.session_factory() as db:
        bookings = list((await db.execute(select(Booking))).scalars().all())
        assert len(bookings) == 1 and bookings[0].status == "CONFIRMED"
        seats = list((await db.execute(select(BookingSeat))).scalars().all())
        assert len(seats) == 2 and all(s.state == "CONFIRMED" for s in seats)
        succeeded = list((await db.execute(
            select(Payment).where(Payment.status == "SUCCEEDED"))).scalars().all())
        assert len(succeeded) == 1  # loser's duplicate charge was refunded
    assert any(r[0] == "ok" for r in results)
    await assert_no_confirmed_conflicts(clean_db)


async def test_08_duplicate_webhook_applied_once(clean_db, show_id):
    status, hold = await try_hold(clean_db, show_id, ["A1"], "user-a")
    assert status == "ok"
    async with clean_db.state.session_factory() as db:
        with pytest.raises(ApiError):
            await booking_service.confirm_booking(
                db, clean_db.state.lock_service, clean_db.state.event_service,
                clean_db.state.settings, user_id="user-a", hold_id=hold.id, scenario="timeout",
            )
        payment = (await db.execute(select(Payment))).scalar_one()

    payload = WebhookPayload(event_id="evt-dup-1", payment_id=payment.id, status="SUCCEEDED")

    async def deliver():
        async with clean_db.state.session_factory() as db:
            return await booking_service.handle_payment_webhook(
                db, clean_db.state.lock_service, clean_db.state.event_service,
                clean_db.state.settings, payload,
            )

    results = await asyncio.gather(deliver(), deliver())
    assert all(r["booking_status"] == "CONFIRMED" for r in results)
    assert sum(1 for r in results if r["duplicate"]) >= 1 or {r["detail"] for r in results} & {"booking_already_confirmed", "duplicate_event"}
    async with clean_db.state.session_factory() as db:
        payments = list((await db.execute(select(Payment))).scalars().all())
        assert len(payments) == 1 and payments[0].status == "SUCCEEDED"
        from app.models.payment import IdempotencyRecord

        records = list((await db.execute(
            select(IdempotencyRecord).where(IdempotencyRecord.scope == "webhook"))).scalars().all())
        assert len(records) == 1
    await assert_no_confirmed_conflicts(clean_db)


async def test_09_redis_unavailable_service_level(clean_db, show_id):
    bad_client = aioredis.from_url("redis://localhost:6399/1", socket_connect_timeout=1, socket_timeout=1)
    bad_locks = SeatLockService(bad_client, 480)
    try:
        async with clean_db.state.session_factory() as db:
            with pytest.raises(ApiError) as raised:
                await hold_service.create_hold(
                    db, bad_locks, clean_db.state.event_service, clean_db.state.settings,
                    user_id="user-a", show_id=show_id, seat_labels=["A1"],
                )
        assert raised.value.status_code == 503
    finally:
        await bad_client.aclose()
    async with clean_db.state.session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(SeatHold))).scalar_one() == 0


async def test_10_database_rejects_duplicate_confirmed_seat(clean_db, show_id):
    async with clean_db.state.session_factory() as db:
        seat = (await db.execute(select(Seat).where(Seat.label == "A1"))).scalar_one()
        seat_id = seat.id  # capture before rollback expires ORM attributes
        first = Booking(show_id=show_id, user_id="u1", status="CONFIRMED", total_amount_cents=25000)
        db.add(first)
        await db.flush()
        db.add(BookingSeat(booking_id=first.id, show_id=show_id, seat_id=seat.id,
                           seat_label="A1", state="CONFIRMED"))
        await db.commit()

        second = Booking(show_id=show_id, user_id="u2", status="CONFIRMED", total_amount_cents=25000)
        db.add(second)
        await db.flush()
        db.add(BookingSeat(booking_id=second.id, show_id=show_id, seat_id=seat.id,
                           seat_label="A1", state="CONFIRMED"))
        with pytest.raises(IntegrityError):  # partial unique index fires
            await db.flush()
        await db.rollback()

        # Cancelling the winner flips state and frees the slot for resale.
        winner_seat = (await db.execute(select(BookingSeat))).scalar_one()
        winner_seat.state = "CANCELLED"
        await db.commit()
        third = Booking(show_id=show_id, user_id="u3", status="CONFIRMED", total_amount_cents=25000)
        db.add(third)
        await db.flush()
        db.add(BookingSeat(booking_id=third.id, show_id=show_id, seat_id=seat_id,
                           seat_label="A1", state="CONFIRMED"))
        await db.commit()
    await assert_no_confirmed_conflicts(clean_db)


async def test_http_level_concurrent_holds(client, show_id):
    async def post_hold(i):
        return await client.post(
            "/api/v1/holds", json={"show_id": str(show_id), "seat_ids": ["A1"]},
            headers={"X-User-Id": f"http-u{i}"},
        )

    responses = await asyncio.gather(*[post_hold(i) for i in range(10)])
    codes = sorted(r.status_code for r in responses)
    assert codes.count(201) == 1 and codes.count(409) == 9
