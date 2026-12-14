from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_event_service, get_lock_service_dep, get_settings_dep
from app.core.config import Settings
from app.core.database import get_db
from app.core.errors import ApiError
from app.core.redis import SeatLockService
from app.schemas.booking import PaymentCreateRequest, PaymentOut, WebhookPayload, WebhookResponse
from app.services import booking_service, payment_service
from app.services.event_service import EventService

router = APIRouter(tags=["payments"])


@router.post("/payments", response_model=PaymentOut, status_code=201)
async def create_payment_endpoint(
    payload: PaymentCreateRequest,
    user_id: str = Depends(get_current_user_id),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
    settings: Settings = Depends(get_settings_dep),
):
    payment = await booking_service.create_payment(
        db, locks, events, settings,
        user_id=user_id, booking_id=payload.booking_id, hold_id=payload.hold_id,
        amount_cents=payload.amount_cents, currency=payload.currency,
        scenario=payload.payment_scenario, idempotency_key=idempotency_key,
    )
    return payment


@router.post("/webhooks/payments", response_model=WebhookResponse)
async def payment_webhook_endpoint(
    request: Request,
    signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
    settings: Settings = Depends(get_settings_dep),
):
    raw_body = await request.body()
    if not payment_service.verify_webhook_signature(settings.webhook_secret, raw_body, signature):
        raise ApiError(401, "INVALID_WEBHOOK_SIGNATURE", "Webhook signature verification failed.")
    try:
        payload = WebhookPayload.model_validate_json(raw_body)
    except Exception as exc:
        raise ApiError(422, "INVALID_WEBHOOK_PAYLOAD", "Webhook payload is invalid.") from exc
    result = await booking_service.handle_payment_webhook(db, locks, events, settings, payload)
    return WebhookResponse(**result)
