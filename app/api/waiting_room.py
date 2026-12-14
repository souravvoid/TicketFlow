import uuid

import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id, get_settings_dep
from app.core.config import Settings
from app.core.database import get_db
from app.core.redis import get_redis
from app.services import waiting_room_service

router = APIRouter(prefix="/waiting-room", tags=["waiting-room"])


class WaitingRoomJoinRequest(BaseModel):
    show_id: uuid.UUID


class WaitingRoomOut(BaseModel):
    show_id: uuid.UUID
    user_id: str
    position: int | None = None
    total_waiting: int
    capacity: int
    admitted: bool


@router.post("/join", response_model=WaitingRoomOut)
async def join(
    payload: WaitingRoomJoinRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis_client: aioredis.Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings_dep),
):
    result = await waiting_room_service.join_waiting_room(
        db, redis_client, show_id=payload.show_id, user_id=user_id,
        capacity=settings.waiting_room_capacity, window_seconds=settings.hold_ttl_seconds,
    )
    return WaitingRoomOut(**result)


@router.get("/{show_id}/status", response_model=WaitingRoomOut)
async def status(
    show_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
    redis_client: aioredis.Redis = Depends(get_redis),
    settings: Settings = Depends(get_settings_dep),
):
    result = await waiting_room_service.waiting_room_status(
        db, redis_client, show_id=show_id, user_id=user_id,
        capacity=settings.waiting_room_capacity, window_seconds=settings.hold_ttl_seconds,
    )
    return WaitingRoomOut(**result)


@router.delete("/{show_id}/leave", status_code=204)
async def leave(
    show_id: uuid.UUID,
    user_id: str = Depends(get_current_user_id),
    redis_client: aioredis.Redis = Depends(get_redis),
):
    await waiting_room_service.leave_waiting_room(redis_client, show_id=show_id, user_id=user_id)
    return Response(status_code=204)
