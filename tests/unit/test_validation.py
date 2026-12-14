"""Pure unit tests: no database, no Redis (run first, per low-RAM plan)."""

import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.schemas.booking import HoldCreate, normalize_seat_labels
from app.services.booking_service import can_transition
from app.services.payment_service import verify_webhook_signature
from app.services.seat_service import as_utc


def test_seat_labels_normalise_case_and_whitespace():
    assert normalize_seat_labels([" a1 ", "B12", "c3"]) == ["A1", "B12", "C3"]


@pytest.mark.parametrize("bad", [["1A"], [""], ["A"], ["TOOLONG1"], ["A-1"]])
def test_seat_labels_reject_invalid(bad):
    with pytest.raises(ValueError):
        normalize_seat_labels(bad)


def test_hold_create_rejects_duplicates_and_more_than_four():
    with pytest.raises(ValueError):
        HoldCreate(show_id=uuid.uuid4(), seat_ids=["A1", "a1"])
    with pytest.raises(ValidationError):
        HoldCreate(show_id=uuid.uuid4(), seat_ids=["A1", "A2", "A3", "A4", "A5"])


def test_booking_state_transitions():
    assert can_transition("PENDING_PAYMENT", "CONFIRMED")
    assert can_transition("PENDING_PAYMENT", "PAYMENT_FAILED")
    assert can_transition("PAYMENT_FAILED", "PENDING_PAYMENT")  # retry within hold
    assert can_transition("CONFIRMED", "CANCELLED")
    assert not can_transition("CONFIRMED", "PENDING_PAYMENT")
    assert not can_transition("EXPIRED", "CONFIRMED")
    assert not can_transition("CANCELLED", "CONFIRMED")


def _sign(body: bytes, secret: str = "s3cret") -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_webhook_signature_valid_and_tamper_detected():
    body = b'{"event_id":"e1","status":"SUCCEEDED"}'
    assert verify_webhook_signature("s3cret", body, _sign(body))
    assert verify_webhook_signature("s3cret", body, f"sha256={_sign(body)}")
    assert not verify_webhook_signature("s3cret", body + b" ", _sign(body))
    assert not verify_webhook_signature("wrong", body, _sign(body))
    assert not verify_webhook_signature("s3cret", body, None)


def test_as_utc_handles_naive_datetimes():
    naive = datetime(2026, 1, 1, 12, 0, 0)
    aware = as_utc(naive)
    assert aware.tzinfo is not None
    assert aware == naive.replace(tzinfo=UTC)
    assert (aware + timedelta(seconds=1)).tzinfo is UTC
