from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.errors import not_found
from app.models.catalog import Movie
from app.schemas.catalog import MovieOut

router = APIRouter(prefix="/movies", tags=["movies"])


@router.get("", response_model=list[MovieOut])
async def list_movies(
    limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Movie).order_by(Movie.title).limit(limit).offset(offset))
    return list(result.scalars().all())


@router.get("/{movie_id}", response_model=MovieOut)
async def get_movie(movie_id: str, db: AsyncSession = Depends(get_db)):
    movie = await db.get(Movie, movie_id)
    if movie is None:
        raise not_found("Movie")
    return movie
