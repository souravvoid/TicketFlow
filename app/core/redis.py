"""Atomic seat locks in Redis.

All multi-seat operations run as Lua scripts on the server. A script runs
without interleaving, so acquire is all-or-nothing and release/verify can
check the ownership token in the same atomic step. The client never does
a separate GET-then-DEL, which would race with expiry and reacquisition.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis
from fastapi import Request

log = logging.getLogger(__name__)


class SeatLockUnavailable(Exception):
    """Redis could not be reached. Callers must fail closed (503)."""


ACQUIRE_LUA = """
for i = 1, #KEYS do
  if redis.call('EXISTS', KEYS[i]) == 1 then
    return 0
  end
end
for i = 1, #KEYS do
  redis.call('SET', KEYS[i], ARGV[1], 'NX', 'EX', ARGV[2])
end
return 1
"""

RELEASE_LUA = """
local released = 0
for i = 1, #KEYS do
  if redis.call('GET', KEYS[i]) == ARGV[1] then
    redis.call('DEL', KEYS[i])
    released = released + 1
  end
end
return released
"""

VERIFY_LUA = """
for i = 1, #KEYS do
  if redis.call('GET', KEYS[i]) ~= ARGV[1] then
    return 0
  end
end
return 1
"""


def lock_key(show_id: str, seat_label: str) -> str:
    return f"seat_lock:{show_id}:{seat_label}"


class SeatLockService:
    def __init__(self, client: aioredis.Redis, ttl_seconds: int):
        self.client = client
        self.ttl_seconds = ttl_seconds

    async def acquire(self, show_id: str, seat_labels: list[str], owner_token: str) -> bool:
        keys = [lock_key(str(show_id), label) for label in seat_labels]
        try:
            result = await self.client.eval(ACQUIRE_LUA, len(keys), *keys, owner_token, self.ttl_seconds)
        except aioredis.RedisError as exc:
            log.warning("redis acquire failed show=%s err=%s", show_id, exc)
            raise SeatLockUnavailable(str(exc)) from exc
        return int(result) == 1

    async def release(self, show_id: str, seat_labels: list[str], owner_token: str) -> int:
        if not seat_labels:
            return 0
        keys = [lock_key(str(show_id), label) for label in seat_labels]
        try:
            result = await self.client.eval(RELEASE_LUA, len(keys), *keys, owner_token)
        except aioredis.RedisError as exc:
            log.warning("redis release failed show=%s err=%s", show_id, exc)
            raise SeatLockUnavailable(str(exc)) from exc
        return int(result)

    async def verify(self, show_id: str, seat_labels: list[str], owner_token: str) -> bool:
        if not seat_labels:
            return False
        keys = [lock_key(str(show_id), label) for label in seat_labels]
        try:
            result = await self.client.eval(VERIFY_LUA, len(keys), *keys, owner_token)
        except aioredis.RedisError as exc:
            log.warning("redis verify failed show=%s err=%s", show_id, exc)
            raise SeatLockUnavailable(str(exc)) from exc
        return int(result) == 1

    async def seat_states(self, show_id: str, seat_labels: list[str]) -> dict[str, tuple[str | None, int]]:
        """Return {label: (owner_token_or_None, ttl_seconds)} for each seat."""
        if not seat_labels:
            return {}
        keys = [lock_key(str(show_id), label) for label in seat_labels]
        try:
            values = await self.client.mget(keys)
            pipe = self.client.pipeline(transaction=False)
            for key in keys:
                pipe.ttl(key)
            ttls = await pipe.execute()
        except aioredis.RedisError as exc:
            raise SeatLockUnavailable(str(exc)) from exc
        return {label: (val, int(ttl)) for label, val, ttl in zip(seat_labels, values, ttls)}


def make_redis_client(redis_url: str, connect_timeout: int = 2, socket_timeout: int = 3) -> aioredis.Redis:
    return aioredis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=connect_timeout,
        socket_timeout=socket_timeout,
    )


async def get_redis(request: Request) -> aioredis.Redis:
    return request.app.state.redis_client


async def get_lock_service(request: Request) -> SeatLockService:
    return request.app.state.lock_service
