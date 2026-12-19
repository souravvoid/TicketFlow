"""Regressions for the three verified P0/P1 defects (audit 19 Dec 2026).

1. Payment idempotency keys are user-scoped and payload-bound.
2. Redis lock expiry cannot leave indefinitely stale ACTIVE hold rows.

All tests use the dedicated test database and Redis DB 1 via conftest.
"""

import asyncio
import uuid

import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.database import Base
from app.main import create_app
from app.models.booking import Booking, BookingSeat, SeatHold
from app.models.payment import IdempotencyRecord, Payment
from app.services import booking_service, hold_service
from app.services.hold_service import reconcile_stale_holds
from tests.conftest import make_show
from tests.conftest import test_settings as make_test_settings

TRUNCATE = (
    "TRUNCATE booking_seats, payments, bookings, idempotency_records, "
    "seat_holds, shows, seats, screens, theatres, movies RESTART IDENTITY CASCADE"
)


async def count(db, model, **where) -> int:
    stmt = select(func.count()).select_from(model)
    for key, value in where.items():
        stmt = stmt.where(getattr(model, key) == value)
    return (await db.execute(stmt)).scalar_one()


# --------------------------------------------------------------------------
# Payment idempotency
# --------------------------------------------------------------------------


async def test_two_users_same_payment_key_are_isolated(client, clean_db):
    r1 = await client.post(
        "/api/v1/payments", json={"amount_cents": 1000},
        headers={"X-User-Id": "user-a", "Idempotency-Key": "shared-key"},
    )
    r2 = await client.post(
        "/api/v1/payments", json={"amount_cents": 2000},
        headers={"X-User-Id": "user-b", "Idempotency-Key": "shared-key"},
    )
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["id"] != r2.json()["id"]
    assert r1.json()["amount_cents"] == 1000
    assert r2.json()["amount_cents"] == 2000


async def test_same_user_same_payment_request_retry(client, clean_db):
    headers = {"X-User-Id": "user-a", "Idempotency-Key": "retry-key"}
    body = {"amount_cents": 1000, "currency": "INR"}
    first = await client.post("/api/v1/payments", json=body, headers=headers)
    second = await client.post("/api/v1/payments", json=body, headers=headers)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    async with clean_db.state.session_factory() as db:
        assert await count(db, Payment) == 1


async def test_same_payment_key_different_payload_rejected(client, clean_db):
    headers = {"X-User-Id": "user-a", "Idempotency-Key": "bound-key"}
    first = await client.post("/api/v1/payments", json={"amount_cents": 1000}, headers=headers)
    second = await client.post("/api/v1/payments", json={"amount_cents": 2000}, headers=headers)
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSE"
    async with clean_db.state.session_factory() as db:
        assert await count(db, Payment) == 1


async def test_simultaneous_same_payment_key_creates_one_payment(client, clean_db):
    headers = {"X-User-Id": "user-a", "Idempotency-Key": "race-key"}
    responses = await asyncio.gather(
        *[client.post("/api/v1/payments", json={"amount_cents": 1000}, headers=headers) for _ in range(10)]
    )
    assert all(r.status_code == 201 for r in responses)
    assert len({r.json()["id"] for r in responses}) == 1
    async with clean_db.state.session_factory() as db:
        assert await count(db, Payment) == 1
        assert await count(db, IdempotencyRecord, scope="payment", key="race-key", user_id="user-a") == 1


async def test_confirm_key_different_payload_rejected(client, clean_db, show_id):
    created = await client.post(
        "/api/v1/holds", json={"show_id": str(show_id), "seat_ids": ["A1"]},
        headers={"X-User-Id": "buyer"},
    )
    assert created.status_code == 201
    hold_id = created.json()["hold_id"]
    headers = {"X-User-Id": "buyer", "Idempotency-Key": "confirm-bound"}
    first = await client.post(
        "/api/v1/bookings/confirm", json={"hold_id": hold_id, "payment_scenario": "success"},
        headers=headers,
    )
    second = await client.post(
        "/api/v1/bookings/confirm", json={"hold_id": hold_id, "payment_scenario": "failure"},
        headers=headers,
    )
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSE"
    async with clean_db.state.session_factory() as db:
        assert await count(db, Booking) == 1


# --------------------------------------------------------------------------
# Hold reconciliation
# --------------------------------------------------------------------------


@pytest_asyncio.fixture
async def short_app():
    application = create_app(make_test_settings(hold_ttl_seconds=1, hold_sweeper_interval_seconds=0))
    try:
        async with application.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(TRUNCATE))
        await application.state.redis_client.flushdb()
        yield application
    finally:
        await application.state.redis_client.aclose()
        await application.state.engine.dispose()


async def make_hold(app, user: str, label: str = "A1"):
    show_id = await make_show(app.state.session_factory)
    async with app.state.session_factory() as db:
        return show_id, await hold_service.create_hold(
            db, app.state.lock_service, app.state.event_service, app.state.settings,
            user_id=user, show_id=show_id, seat_labels=[label],
        )


async def reconcile(app):
    async with app.state.session_factory() as db:
        return await reconcile_stale_holds(db, app.state.lock_service, app.state.event_service)


async def test_ttl_expiry_with_sweeper_disabled_then_reconciled(short_app):
    show_id, hold = await make_hold(short_app, "u1")
    await asyncio.sleep(1.3)
    states = await short_app.state.lock_service.seat_states(str(show_id), ["A1"])
    assert states["A1"][0] is None
    # Sweeper is disabled: the row is stale until reconciliation runs.
    async with short_app.state.session_factory() as db:
        assert (await db.get(SeatHold, hold.id)).status == "ACTIVE"
        expired = await reconcile_stale_holds(
            db, short_app.state.lock_service, short_app.state.event_service
        )
    assert expired == 1
    async with short_app.state.session_factory() as db:
        assert (await db.get(SeatHold, hold.id)).status == "EXPIRED"


async def test_redis_expiry_then_another_user_holds_same_seat(short_app):
    show_id, first = await make_hold(short_app, "u1")
    await asyncio.sleep(1.3)
    # Second user can acquire the expired lock.
    async with short_app.state.session_factory() as db:
        second = await hold_service.create_hold(
            db, short_app.state.lock_service, short_app.state.event_service, short_app.state.settings,
            user_id="u2", show_id=show_id, seat_labels=["A1"],
        )
    assert await reconcile(short_app) == 1  # only the first hold expires
    async with short_app.state.session_factory() as db:
        assert (await db.get(SeatHold, first.id)).status == "EXPIRED"
        assert (await db.get(SeatHold, second.id)).status == "ACTIVE"
        conflicts = (await db.execute(
            select(func.count()).select_from(BookingSeat)
            .where(BookingSeat.state == "CONFIRMED")
            .group_by(BookingSeat.show_id, BookingSeat.seat_id)
            .having(func.count() > 1)
        )).all()
        assert conflicts == []


async def test_confirmation_racing_with_expiration(short_app):
    _show_id, hold = await make_hold(short_app, "buyer")
    await asyncio.sleep(0.9)

    async def confirm(i: int):
        async with short_app.state.session_factory() as db:
            try:
                await booking_service.confirm_booking(
                    db, short_app.state.lock_service, short_app.state.event_service,
                    short_app.state.settings, user_id="buyer", hold_id=hold.id,
                    idempotency_key=f"edge-{i}",
                )
                return 201
            except Exception as exc:
                return getattr(exc, "status_code", type(exc).__name__)

    results = await asyncio.gather(*[confirm(i) for i in range(10)], reconcile(short_app))
    codes = results[:-1]
    assert codes.count(201) == 1
    assert all(c in (201, 409, 410) for c in codes)
    async with short_app.state.session_factory() as db:
        assert await count(db, Booking, status="CONFIRMED") == 1
        conflicts = (await db.execute(
            select(func.count()).select_from(BookingSeat)
            .where(BookingSeat.state == "CONFIRMED")
            .group_by(BookingSeat.show_id, BookingSeat.seat_id)
            .having(func.count() > 1)
        )).all()
        assert conflicts == []


async def test_reconciliation_is_safe_when_run_more_than_once(short_app):
    _, hold = await make_hold(short_app, "u1")
    await asyncio.sleep(1.3)
    counts = await asyncio.gather(reconcile(short_app), reconcile(short_app), reconcile(short_app))
    assert sum(counts) == 1
    assert await reconcile(short_app) == 0
    async with short_app.state.session_factory() as db:
        assert (await db.get(SeatHold, hold.id)).status == "EXPIRED"


async def test_reconciliation_preserves_valid_active_holds(short_app):
    _, hold = await make_hold(short_app, "u1")
    assert await reconcile(short_app) == 0
    async with short_app.state.session_factory() as db:
        row = await db.get(SeatHold, hold.id)
        assert row.status == "ACTIVE"
        assert uuid.UUID(str(row.id)) == hold.id
