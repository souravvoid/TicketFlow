import uuid

from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_event_service, get_lock_service_dep, get_settings_dep
from app.core.config import Settings
from app.core.database import get_db
from app.core.redis import SeatLockService
from app.schemas.booking import HoldCreate, HoldOut
from app.services.event_service import EventService
from app.services.hold_service import create_hold, get_hold, release_hold

router = APIRouter(prefix="/holds", tags=["holds"])


def _to_out(hold, remaining: int | None) -> HoldOut:
    return HoldOut(
        hold_id=hold.id,
        show_id=hold.show_id,
        user_id=hold.user_id,
        seat_ids=list(hold.seat_labels),
        status=hold.status,
        expires_at=hold.expires_at,
        remaining_seconds=remaining,
    )


@router.post("", response_model=HoldOut, status_code=201)
async def create_hold_endpoint(
    payload: HoldCreate,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
    settings: Settings = Depends(get_settings_dep),
):
    hold = await create_hold(
        db, locks, events, settings, user_id=user_id, show_id=payload.show_id, seat_labels=payload.seat_ids
    )
    return _to_out(hold, settings.hold_ttl_seconds)


@router.get("/{hold_id}", response_model=HoldOut)
async def get_hold_endpoint(
    hold_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
):
    hold, remaining = await get_hold(db, locks, events, user_id=user_id, hold_id=hold_id)
    return _to_out(hold, remaining)


@router.delete("/{hold_id}", status_code=204)
async def delete_hold_endpoint(
    hold_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
    events: EventService = Depends(get_event_service),
):
    await release_hold(db, locks, events, user_id=user_id, hold_id=hold_id)
    return Response(status_code=204)
