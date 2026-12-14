"""Demo seed: 1 movie, 1 theatre/screen, 200 seats (10 rows x 20), 2 shows."""

import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.catalog import Movie, Screen, Seat, Show, Theatre
from app.services.seat_service import utcnow

log = logging.getLogger(__name__)

DEMO_MOVIE_TITLE = "Demo Feature"


async def seed_demo_data(session_factory: async_sessionmaker[AsyncSession]) -> bool:
    async with session_factory() as db:
        existing = (
            await db.execute(select(Movie.id).where(Movie.title == DEMO_MOVIE_TITLE))
        ).scalar_one_or_none()
        if existing is not None:
            return False
        movie = Movie(
            title=DEMO_MOVIE_TITLE,
            description="Sample movie for local development.",
            duration_minutes=135,
            language="English",
            genre="Drama",
        )
        theatre = Theatre(name="TicketFlow Grand", city="Bengaluru", address="Demo Street 1")
        db.add_all([movie, theatre])
        await db.flush()
        screen = Screen(theatre_id=theatre.id, name="Screen 1")
        db.add(screen)
        await db.flush()
        seats = []
        for row_idx in range(10):
            row = chr(ord("A") + row_idx)
            for number in range(1, 21):
                seats.append(
                    Seat(
                        screen_id=screen.id,
                        row_label=row,
                        seat_number=number,
                        label=f"{row}{number}",
                        seat_type="PREMIUM" if row in {"A", "B"} else "STANDARD",
                    )
                )
        db.add_all(seats)
        starts = utcnow() + timedelta(hours=2)
        for offset_hours in (0, 5):
            db.add(
                Show(
                    movie_id=movie.id,
                    screen_id=screen.id,
                    starts_at=starts + timedelta(hours=offset_hours),
                    ends_at=starts + timedelta(hours=offset_hours, minutes=150),
                    price_cents=25000,
                    currency="INR",
                )
            )
        await db.commit()
        log.info("seeded demo data: movie, theatre, screen, 200 seats, 2 shows")
        return True
