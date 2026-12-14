import uuid
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.models.booking import Booking

from sqlalchemy import JSON, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base, TimestampMixin, new_uuid


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"


class Payment(Base, TimestampMixin):
    """One row per payment attempt. A booking may have many attempts."""

    __tablename__ = "payments"
    __table_args__ = (
        Index("ix_payments_booking_status", "booking_id", "status"),
        Index("ix_payments_status", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE"), nullable=True, index=True
    )
    hold_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("seat_holds.id", ondelete="SET NULL"), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=PaymentStatus.PENDING.value)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="mock")
    provider_ref: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True, index=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    provider_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    booking: Mapped["Booking | None"] = relationship(back_populates="payments")


class IdempotencyRecord(Base, TimestampMixin):
    """Deduplication store for confirm/payment calls and provider webhooks."""

    __tablename__ = "idempotency_records"
    __table_args__ = (
        Index("uq_idem_scope_key_user", "scope", "key", "user_id", unique=True),
        Index(
            "uq_idem_provider_event",
            "provider_event_id",
            unique=True,
            postgresql_where=text("provider_event_id IS NOT NULL"),
            sqlite_where=text("provider_event_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=new_uuid)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)  # booking_confirm | payment | webhook
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    provider_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
