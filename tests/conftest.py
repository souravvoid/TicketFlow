import os
import uuid
from datetime import timedelta

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import Settings
from app.core.database import Base
from app.main import create_app
from app.models import (
    Booking,
    BookingSeat,
    IdempotencyRecord,
    Movie,
    Payment,
    Screen,
    Seat,
    SeatHold,
    Show,
    Theatre,
)
from app.services.seat_service import utcnow

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://ticketflow:ticketflow_dev@localhost:5433/ticketflow"
)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/1")


def test_settings(**overrides) -> Settings:
    kwargs = {
        "database_url": TEST_DB_URL,
        "redis_url": TEST_REDIS_URL,
        "seed_demo_data": False,
        "hold_sweeper_interval_seconds": 0,
        "webhook_secret": "test-webhook-secret",
        "hold_ttl_seconds": 480,
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)


@pytest_asyncio.fixture
async def app():
    application = create_app(test_settings())
    try:
        async with application.state.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await application.state.redis_client.flushdb()
        yield application
    finally:
        await application.state.redis_client.aclose()
        await application.state.engine.dispose()


@pytest_asyncio.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def clean_db(app):
    """Truncate every table and flush Redis DB 1. Requested explicitly by
    integration/concurrency tests so unit tests never need infrastructure."""
    engine = app.state.engine
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE booking_seats, payments, bookings, idempotency_records, "
                "seat_holds, shows, seats, screens, theatres, movies RESTART IDENTITY CASCADE"
            )
        )
    await app.state.redis_client.flushdb()
    yield app


async def make_show(session_factory, *, labels: list[str] | None = None, price_cents: int = 25000) -> uuid.UUID:
    labels = labels or [f"{chr(ord('A') + i // 20)}{i % 20 + 1}" for i in range(20)]
    async with session_factory() as db:
        movie = Movie(title=f"Movie {uuid.uuid4().hex[:6]}", duration_minutes=120)
        theatre = Theatre(name="Test Theatre", city="Testville")
        db.add_all([movie, theatre])
        await db.flush()
        screen = Screen(theatre_id=theatre.id, name="Screen 1")
        db.add(screen)
        await db.flush()
        for label in labels:
            row = "".join(ch for ch in label if ch.isalpha())
            number = int("".join(ch for ch in label if ch.isdigit()))
            db.add(Seat(screen_id=screen.id, row_label=row, seat_number=number, label=label, seat_type="STANDARD"))
        starts = utcnow() + timedelta(hours=3)
        show = Show(
            movie_id=movie.id, screen_id=screen.id, starts_at=starts,
            ends_at=starts + timedelta(hours=2), price_cents=price_cents, currency="INR",
        )
        db.add(show)
        await db.commit()
        return show.id


@pytest_asyncio.fixture
async def show_id(clean_db):
    return await make_show(clean_db.state.session_factory)


__all__ = [
    "TEST_DB_URL",
    "TEST_REDIS_URL",
    "Booking",
    "BookingSeat",
    "IdempotencyRecord",
    "Payment",
    "SeatHold",
    "make_show",
    "test_settings",
]
