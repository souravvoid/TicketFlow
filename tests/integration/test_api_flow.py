"""Integration tests against real PostgreSQL + Redis (sequential).

Run: uv run pytest tests/integration
Requires: docker compose up -d postgres redis
"""

import hashlib
import hmac
import json

from sqlalchemy import func, select

from app.models.booking import Booking, SeatHold
from app.models.payment import Payment
from tests.conftest import test_settings as make_test_settings

SECRET = "test-webhook-secret"


def sign_raw(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


async def post_webhook(client, payload: dict, event_id: str | None = None):
    body = json.dumps(payload).encode()
    return await client.post(
        "/api/v1/webhooks/payments", content=body,
        headers={"X-Webhook-Signature": sign_raw(body), "Content-Type": "application/json"},
    )


async def hold(client, show_id, seats, user):
    return await client.post(
        "/api/v1/holds", json={"show_id": str(show_id), "seat_ids": seats}, headers={"X-User-Id": user}
    )


async def seat_status(client, show_id, label):
    seats = (await client.get(f"/api/v1/shows/{show_id}/seats")).json()["seats"]
    return next(s for s in seats if s["label"] == label)


async def test_health_and_ready(client, clean_db):
    assert (await client.get("/health")).status_code == 200
    ready = await client.get("/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"


async def test_catalog_and_seat_listing(client, show_id):
    movies = await client.get("/api/v1/movies")
    assert movies.status_code == 200 and len(movies.json()) == 1
    shows = await client.get("/api/v1/shows")
    assert shows.status_code == 200 and shows.json()[0]["id"] == str(show_id)
    seats = await client.get(f"/api/v1/shows/{show_id}/seats")
    assert seats.status_code == 200 and len(seats.json()["seats"]) == 20
    assert (await client.get("/api/v1/movies/00000000-0000-0000-0000-000000000000")).status_code == 404
    assert (await client.get("/api/v1/shows/00000000-0000-0000-0000-000000000000/seats")).status_code == 404


async def test_hold_confirm_happy_path_and_conflicts(client, clean_db, show_id):
    created = await hold(client, show_id, ["A1", "A2"], "user-1")
    assert created.status_code == 201
    body = created.json()
    assert body["remaining_seconds"] > 0 and body["status"] == "ACTIVE"
    assert (await seat_status(client, show_id, "A1"))["status"] == "HELD"

    # Rival cannot take a held or a confirmed seat.
    assert (await hold(client, show_id, ["A1"], "user-2")).status_code == 409

    confirmed = await client.post(
        "/api/v1/bookings/confirm", json={"hold_id": body["hold_id"]}, headers={"X-User-Id": "user-1"}
    )
    assert confirmed.status_code == 201, confirmed.text
    assert confirmed.json()["status"] == "CONFIRMED"
    assert confirmed.json()["total_amount_cents"] == 50000
    assert (await seat_status(client, show_id, "A1"))["status"] == "CONFIRMED"
    assert (await hold(client, show_id, ["A1"], "user-3")).status_code == 409

    # Duplicate confirm of the consumed hold returns the same booking, no new payment.
    again = await client.post(
        "/api/v1/bookings/confirm", json={"hold_id": body["hold_id"]}, headers={"X-User-Id": "user-1"}
    )
    assert again.status_code == 201 and again.json()["id"] == confirmed.json()["id"]


async def test_hold_release_ownership(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A5"], "owner")).json()
    # Another user cannot release it; the lock stays.
    assert (await client.delete(f"/api/v1/holds/{created['hold_id']}", headers={"X-User-Id": "intruder"})).status_code == 403
    assert (await seat_status(client, show_id, "A5"))["status"] == "HELD"
    # Owner releases; seat becomes available.
    assert (await client.delete(f"/api/v1/holds/{created['hold_id']}", headers={"X-User-Id": "owner"})).status_code == 204
    assert (await seat_status(client, show_id, "A5"))["status"] == "AVAILABLE"
    got = await client.get(f"/api/v1/holds/{created['hold_id']}", headers={"X-User-Id": "owner"})
    assert got.json()["status"] == "RELEASED"


async def test_hold_validation_errors(client, clean_db, show_id):
    assert (await hold(client, show_id, ["Z9"], "u1")).status_code == 422  # not in this screen
    assert (await hold(client, show_id, ["A1", "A2", "A3", "A4", "A5"], "u1")).status_code == 422  # max 4
    assert (await hold(client, show_id, ["bad-label"], "u1")).status_code == 422
    assert (await hold(client, "00000000-0000-0000-0000-000000000000", ["A1"], "u1")).status_code == 404


async def test_payment_failure_keeps_hold_then_retry_succeeds(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A6"], "buyer")).json()
    failed = await client.post(
        "/api/v1/bookings/confirm",
        json={"hold_id": created["hold_id"], "payment_scenario": "failure"},
        headers={"X-User-Id": "buyer"},
    )
    assert failed.status_code == 402
    assert (await seat_status(client, show_id, "A6"))["status"] == "HELD"  # retry window intact
    async with clean_db.state.session_factory() as db:
        booking = (await db.execute(select(Booking))).scalar_one()
        assert booking.status == "PAYMENT_FAILED"

    retried = await client.post(
        "/api/v1/bookings/confirm", json={"hold_id": created["hold_id"]}, headers={"X-User-Id": "buyer"}
    )
    assert retried.status_code == 201 and retried.json()["status"] == "CONFIRMED"
    assert retried.json()["id"] == str(booking.id)  # same booking row reused


async def test_payment_timeout_then_webhook_success_and_duplicate(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A7"], "buyer")).json()
    pending = await client.post(
        "/api/v1/bookings/confirm",
        json={"hold_id": created["hold_id"], "payment_scenario": "timeout"},
        headers={"X-User-Id": "buyer"},
    )
    assert pending.status_code == 202
    async with clean_db.state.session_factory() as db:
        payment = (await db.execute(select(Payment))).scalar_one()
        assert payment.status == "PENDING"

    payload = {"event_id": "evt-success-1", "payment_id": str(payment.id), "status": "SUCCEEDED"}
    first = await post_webhook(client, payload)
    assert first.status_code == 200 and first.json()["duplicate"] is False, first.text
    assert first.json()["booking_status"] == "CONFIRMED"
    assert (await seat_status(client, show_id, "A7"))["status"] == "CONFIRMED"

    duplicate = await post_webhook(client, payload)
    assert duplicate.status_code == 200 and duplicate.json()["duplicate"] is True
    async with clean_db.state.session_factory() as db:
        payments = list((await db.execute(select(Payment))).scalars().all())
        assert len(payments) == 1 and payments[0].status == "SUCCEEDED"  # no refund, no double-apply


async def test_webhook_bad_signature_rejected(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A8"], "buyer")).json()
    await client.post(
        "/api/v1/bookings/confirm",
        json={"hold_id": created["hold_id"], "payment_scenario": "timeout"},
        headers={"X-User-Id": "buyer"},
    )
    async with clean_db.state.session_factory() as db:
        payment = (await db.execute(select(Payment))).scalar_one()
    body = json.dumps({"event_id": "evt-x", "payment_id": str(payment.id), "status": "SUCCEEDED"}).encode()
    resp = await client.post(
        "/api/v1/webhooks/payments", content=body,
        headers={"X-Webhook-Signature": "deadbeef", "Content-Type": "application/json"},
    )
    assert resp.status_code == 401


async def test_webhook_failure_marks_payment_failed(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A9"], "buyer")).json()
    await client.post(
        "/api/v1/bookings/confirm",
        json={"hold_id": created["hold_id"], "payment_scenario": "timeout"},
        headers={"X-User-Id": "buyer"},
    )
    async with clean_db.state.session_factory() as db:
        payment = (await db.execute(select(Payment))).scalar_one()
    resp = await post_webhook(
        client, {"event_id": "evt-fail-1", "payment_id": str(payment.id), "status": "FAILED",
                 "failure_reason": "insufficient_funds"}
    )
    assert resp.status_code == 200 and resp.json()["booking_status"] == "PAYMENT_FAILED"
    assert (await seat_status(client, show_id, "A9"))["status"] == "HELD"  # hold window still open


async def test_payment_idempotency_key(client, clean_db, show_id):
    headers = {"X-User-Id": "buyer", "Idempotency-Key": "pay-key-1"}
    first = await client.post("/api/v1/payments", json={"amount_cents": 1000}, headers=headers)
    second = await client.post("/api/v1/payments", json={"amount_cents": 1000}, headers=headers)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]


async def test_cancel_booking_frees_seats_and_refunds(client, clean_db, show_id):
    created = (await hold(client, show_id, ["A11"], "buyer")).json()
    confirmed = (
        await client.post("/api/v1/bookings/confirm", json={"hold_id": created["hold_id"]},
                          headers={"X-User-Id": "buyer"})
    ).json()
    assert (await client.post(f"/api/v1/bookings/{confirmed['id']}/cancel",
                               headers={"X-User-Id": "someone-else"})).status_code == 403
    cancelled = await client.post(f"/api/v1/bookings/{confirmed['id']}/cancel", headers={"X-User-Id": "buyer"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "CANCELLED"
    assert (await seat_status(client, show_id, "A11"))["status"] == "AVAILABLE"
    async with clean_db.state.session_factory() as db:
        payment = (await db.execute(select(Payment))).scalar_one()
        assert payment.status == "REFUNDED"
    # Seat can be sold again after cancellation (partial index slot freed).
    assert (await hold(client, show_id, ["A11"], "buyer2")).status_code == 201
    # Cancel is idempotent.
    again = await client.post(f"/api/v1/bookings/{confirmed['id']}/cancel", headers={"X-User-Id": "buyer"})
    assert again.status_code == 200


async def test_redis_unavailable_fails_closed(client, clean_db, show_id):
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app

    bad_app = create_app(make_test_settings(redis_url="redis://localhost:6399/1",
                                       redis_socket_connect_timeout=1, redis_socket_timeout=1))
    try:
        async with AsyncClient(transport=ASGITransport(app=bad_app), base_url="http://test") as bad:
            resp = await bad.post("/api/v1/holds", json={"show_id": str(show_id), "seat_ids": ["A1"]},
                                  headers={"X-User-Id": "buyer"})
            assert resp.status_code == 503, resp.text
            assert (await bad.get(f"/api/v1/shows/{show_id}/seats")).status_code == 503
    finally:
        await bad_app.state.redis_client.aclose()
        await bad_app.state.engine.dispose()
    async with clean_db.state.session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(SeatHold))).scalar_one() == 0
