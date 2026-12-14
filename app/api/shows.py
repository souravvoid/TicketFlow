import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_lock_service_dep
from app.core.database import get_db
from app.core.redis import SeatLockService
from app.models.catalog import Show
from app.schemas.catalog import SeatOut, SeatsResponse, ShowOut
from app.services import seat_service

router = APIRouter(prefix="/shows", tags=["shows"])


@router.get("", response_model=list[ShowOut])
async def list_shows(
    movie_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Show).order_by(Show.starts_at).limit(limit).offset(offset)
    if movie_id is not None:
        stmt = stmt.where(Show.movie_id == movie_id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


@router.get("/{show_id}", response_model=ShowOut)
async def get_show(show_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await seat_service.get_show_or_404(db, show_id)


@router.get("/{show_id}/seats", response_model=SeatsResponse)
async def get_show_seats(
    show_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    locks: SeatLockService = Depends(get_lock_service_dep),
):
    data = await seat_service.list_show_seats(db, locks, show_id)
    return SeatsResponse(show_id=data["show_id"], seats=[SeatOut(**seat) for seat in data["seats"]])
