"""Basic waiting room (MVP): a Redis sorted set per show.

Members are users; score is join time. Entries older than the hold TTL are
pruned on each call. The first `capacity` users are admitted immediately;
the rest wait and poll their position. This is admission control for the
UI/edge only — it never grants seat rights; Redis locks + PostgreSQL do.
"""

import asyncio
import time
import uuid

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ApiError
from app.services.seat_service import get_show_or_404


def _now() -> float:
    return time.time()


# Scores must increase in join order within this process. A wall-clock step
# backwards (NTP, VM suspend) would otherwise give later joiners smaller
# scores and wrong ranks. The guard keeps scores strictly increasing.
_last_score = 0.0
_score_lock = asyncio.Lock()


async def _next_score() -> float:
    global _last_score
    async with _score_lock:
        _last_score = max(_now(), _last_score + 0.001)
        return _last_score


def _key(show_id: uuid.UUID) -> str:
    return f"waiting:{show_id}"


async def _prune(redis_client: aioredis.Redis, show_id: uuid.UUID, window_seconds: int) -> None:
    cutoff = _now() - window_seconds
    await redis_client.zremrangebyscore(_key(show_id), "-inf", cutoff)


async def _status(redis_client: aioredis.Redis, show_id: uuid.UUID, user_id: str, capacity: int) -> dict:
    rank = await redis_client.zrank(_key(show_id), user_id)
    total = await redis_client.zcard(_key(show_id))
    position = int(rank) if rank is not None else None
    return {
        "show_id": show_id,
        "user_id": user_id,
        "position": position,
        "total_waiting": int(total),
        "capacity": capacity,
        "admitted": position is not None and position < capacity,
    }


async def join_waiting_room(
    db: AsyncSession, redis_client: aioredis.Redis, *, show_id: uuid.UUID, user_id: str,
    capacity: int, window_seconds: int,
) -> dict:
    await get_show_or_404(db, show_id)
    try:
        await _prune(redis_client, show_id, window_seconds)
        await redis_client.zadd(_key(show_id), {user_id: await _next_score()}, nx=True)
        return await _status(redis_client, show_id, user_id, capacity)
    except aioredis.RedisError as exc:
        raise ApiError(503, "REDIS_UNAVAILABLE", "Waiting room is temporarily unavailable.") from exc


async def waiting_room_status(
    db: AsyncSession, redis_client: aioredis.Redis, *, show_id: uuid.UUID, user_id: str,
    capacity: int, window_seconds: int,
) -> dict:
    await get_show_or_404(db, show_id)
    try:
        await _prune(redis_client, show_id, window_seconds)
        return await _status(redis_client, show_id, user_id, capacity)
    except aioredis.RedisError as exc:
        raise ApiError(503, "REDIS_UNAVAILABLE", "Waiting room is temporarily unavailable.") from exc


async def leave_waiting_room(redis_client: aioredis.Redis, *, show_id: uuid.UUID, user_id: str) -> None:
    try:
        await redis_client.zrem(_key(show_id), user_id)
    except aioredis.RedisError as exc:
        raise ApiError(503, "REDIS_UNAVAILABLE", "Waiting room is temporarily unavailable.") from exc
