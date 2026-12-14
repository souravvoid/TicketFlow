"""WebSocket seat updates: snapshot on connect, then live seat.held events.

Uses FastAPI's TestClient websocket_connect (see official testing docs).
Data is seeded through a throwaway async engine because TestClient runs the
app on its own portal loop.
"""

import asyncio

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import Base, make_engine, make_session_factory
from app.core.redis import make_redis_client
from app.main import create_app
from tests.conftest import TEST_DB_URL, TEST_REDIS_URL, make_show
from tests.conftest import test_settings as make_test_settings


async def _prepare() -> str:
    engine = make_engine(TEST_DB_URL)
    factory = make_session_factory(engine)
    redis_client = make_redis_client(TEST_REDIS_URL)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(
                "TRUNCATE booking_seats, payments, bookings, idempotency_records, "
                "seat_holds, shows, seats, screens, theatres, movies RESTART IDENTITY CASCADE"))
        await redis_client.flushdb()
        return await make_show(factory)
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def _cleanup() -> None:
    engine = make_engine(TEST_DB_URL)
    redis_client = make_redis_client(TEST_REDIS_URL)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(
                "TRUNCATE booking_seats, payments, bookings, idempotency_records, "
                "seat_holds, shows, seats, screens, theatres, movies RESTART IDENTITY CASCADE"))
        await redis_client.flushdb()
    finally:
        await redis_client.aclose()
        await engine.dispose()


def test_websocket_snapshot_then_seat_held_event():
    show_id = asyncio.run(_prepare())
    app = create_app(make_test_settings())
    try:
        with TestClient(app) as client, client.websocket_connect(f"/ws/shows/{show_id}/seats") as ws:
            snapshot = ws.receive_json()
            assert snapshot["event"] == "seat.snapshot"
            assert len(snapshot["seats"]) == 20
            assert snapshot["seats"][0]["status"] == "AVAILABLE"

            created = client.post(
                "/api/v1/holds",
                json={"show_id": str(show_id), "seat_ids": ["A1"]},
                headers={"X-User-Id": "ws-user"},
            )
            assert created.status_code == 201, created.text

            event = ws.receive_json()
            assert event["event"] == "seat.held"
            assert event["seat_id"] == "A1"
            assert event["show_id"] == str(show_id)
    finally:
        asyncio.run(_cleanup())
