import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, new_uuid


class Movie(Base, TimestampMixin):
    __tablename__ = "movies"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    title: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=120)
    language: Mapped[str] = mapped_column(String(32), nullable=False, default="English")
    genre: Mapped[str] = mapped_column(String(64), nullable=False, default="Drama")
    poster_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    shows: Mapped[list["Show"]] = relationship(back_populates="movie", cascade="all, delete-orphan")


class Theatre(Base, TimestampMixin):
    __tablename__ = "theatres"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    city: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    address: Mapped[str | None] = mapped_column(String(512), nullable=True)

    screens: Mapped[list["Screen"]] = relationship(back_populates="theatre", cascade="all, delete-orphan")


class Screen(Base, TimestampMixin):
    __tablename__ = "screens"
    __table_args__ = (UniqueConstraint("theatre_id", "name", name="uq_screen_name_per_theatre"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    theatre_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("theatres.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)

    theatre: Mapped[Theatre] = relationship(back_populates="screens")
    seats: Mapped[list["Seat"]] = relationship(back_populates="screen", cascade="all, delete-orphan")
    shows: Mapped[list["Show"]] = relationship(back_populates="screen", cascade="all, delete-orphan")


class Seat(Base, TimestampMixin):
    __tablename__ = "seats"
    __table_args__ = (UniqueConstraint("screen_id", "label", name="uq_seat_label_per_screen"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    screen_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("screens.id", ondelete="CASCADE"), nullable=False, index=True)
    row_label: Mapped[str] = mapped_column(String(8), nullable=False)
    seat_number: Mapped[int] = mapped_column(Integer, nullable=False)
    label: Mapped[str] = mapped_column(String(16), nullable=False)  # e.g. "A1"
    seat_type: Mapped[str] = mapped_column(String(16), nullable=False, default="STANDARD")

    screen: Mapped[Screen] = relationship(back_populates="seats")


class Show(Base, TimestampMixin):
    __tablename__ = "shows"
    __table_args__ = (Index("ix_shows_starts_at", "starts_at"), Index("ix_shows_movie_starts", "movie_id", "starts_at"))

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    movie_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("movies.id", ondelete="CASCADE"), nullable=False, index=True)
    screen_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("screens.id", ondelete="CASCADE"), nullable=False, index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=25000)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")

    movie: Mapped[Movie] = relationship(back_populates="shows")
    screen: Mapped[Screen] = relationship(back_populates="shows")
