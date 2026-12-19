"""Mock payment provider + webhook signature verification + idempotency store."""

import hashlib
import hmac
import json
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import conflict
from app.models.payment import IdempotencyRecord, Payment, PaymentStatus


def verify_webhook_signature(secret: str, raw_body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    provided = signature.removeprefix("sha256=").strip()
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, provided)


def request_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def scoped_payment_key(user_id: str, key: str) -> str:
    """Namespace a client key by user; payment keys must never be global."""
    return f"payment:{user_id}:{key}"


def assert_same_payload(record: IdempotencyRecord | None, expected_hash: str) -> None:
    """A key may only be reused for a byte-identical canonical request."""
    if record is not None and record.request_hash and record.request_hash != expected_hash:
        raise conflict(
            "IDEMPOTENCY_KEY_REUSE",
            "Idempotency-Key was already used with a different request payload.",
        )


async def get_idempotency(
    db: AsyncSession, scope: str, key: str, user_id: str = ""
) -> IdempotencyRecord | None:
    result = await db.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.scope == scope,
            IdempotencyRecord.key == key,
            IdempotencyRecord.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_webhook_record(db: AsyncSession, event_id: str) -> IdempotencyRecord | None:
    result = await db.execute(
        select(IdempotencyRecord).where(IdempotencyRecord.provider_event_id == event_id)
    )
    return result.scalar_one_or_none()


async def get_payment_by_key(db: AsyncSession, idempotency_key: str) -> Payment | None:
    result = await db.execute(select(Payment).where(Payment.idempotency_key == idempotency_key))
    return result.scalar_one_or_none()


async def get_payment_for_user(db: AsyncSession, user_id: str, key: str) -> Payment | None:
    return await get_payment_by_key(db, scoped_payment_key(user_id, key))


async def create_payment_attempt(
    db: AsyncSession,
    *,
    booking_id: uuid.UUID | None,
    hold_id: uuid.UUID | None,
    amount_cents: int,
    currency: str,
    idempotency_key: str | None,
) -> Payment:
    if idempotency_key:
        existing = await get_payment_by_key(db, idempotency_key)
        if existing is not None:
            return existing
    payment = Payment(
        booking_id=booking_id,
        hold_id=hold_id,
        amount_cents=amount_cents,
        currency=currency,
        status=PaymentStatus.PENDING.value,
        provider="mock",
        provider_ref=f"mock_{uuid.uuid4().hex}",
        idempotency_key=idempotency_key,
        provider_payload={"scenario_hint": "see apply_mock_scenario"},
    )
    db.add(payment)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if idempotency_key:
            existing = await get_payment_by_key(db, idempotency_key)
            if existing is not None:
                return existing
        raise
    await db.refresh(payment)
    return payment


async def apply_mock_scenario(db: AsyncSession, payment: Payment, scenario: str) -> Payment:
    """Synchronous mock-provider outcome. 'timeout' stays PENDING for a later webhook."""
    if scenario == "success":
        payment.status = PaymentStatus.SUCCEEDED.value
        payment.failure_reason = None
    elif scenario == "failure":
        payment.status = PaymentStatus.FAILED.value
        payment.failure_reason = "simulated_decline"
    elif scenario == "timeout":
        payment.status = PaymentStatus.PENDING.value
        payment.failure_reason = "provider_timeout"
    payment.provider_payload = {"provider": "mock", "outcome": scenario}
    await db.commit()
    await db.refresh(payment)
    return payment


async def record_idempotency(
    db: AsyncSession,
    *,
    scope: str,
    key: str,
    user_id: str = "",
    provider_event_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    response_status: int | None = None,
    detail: str | None = None,
    request_hash: str | None = None,
) -> IdempotencyRecord | None:
    """Insert a dedupe record. Returns the existing record if a concurrent
    writer won the race (unique constraint), else the new record. Caller must
    not have uncommitted work it wants kept before calling on a race path."""
    record = IdempotencyRecord(
        scope=scope,
        key=key,
        user_id=user_id,
        request_hash=request_hash,
        provider_event_id=provider_event_id,
        resource_type=resource_type,
        resource_id=resource_id,
        response_status=response_status,
        detail=detail,
    )
    db.add(record)
    try:
        await db.commit()
        return record
    except IntegrityError:
        await db.rollback()
        if provider_event_id:
            return await get_webhook_record(db, provider_event_id)
        return await get_idempotency(db, scope, key, user_id)
