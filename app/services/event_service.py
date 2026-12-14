"""Seat event publishing.

Interface: publish(show_id, event_type, seat_label, expires_at).
Transport today: Redis Pub/Sub channel `show:{show_id}:events`, plus a local
broadcaster callback wired by the WebSocket manager in the same process.
Replace RedisEventPublisher.publish internals with Kafka later; callers and
the WebSocket payload shape stay the same. Events are hints for UIs only —
PostgreSQL + Redis lock state remain authoritative.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime

import redis.asyncio as aioredis

log = logging.getLogger(__name__)

LocalBroadcaster = Callable[[str, dict], Awaitable[None]]


class EventService:
    def __init__(self, redis_client: aioredis.Redis | None = None, local_broadcaster: LocalBroadcaster | None = None):
        self.redis_client = redis_client
        self.local_broadcaster = local_broadcaster

    @staticmethod
    def channel(show_id: str) -> str:
        return f"show:{show_id}:events"

    async def publish(
        self,
        show_id: uuid.UUID | str,
        event_type: str,
        seat_label: str | None = None,
        expires_at: datetime | None = None,
        extra: dict | None = None,
    ) -> dict:
        event: dict = {
            "event_id": uuid.uuid4().hex,
            "event": event_type,
            "show_id": str(show_id),
            "seat_id": seat_label,
            "expires_at": expires_at.isoformat() if expires_at else None,
        }
        if extra:
            event.update(extra)
        payload = json.dumps(event)
        if self.redis_client is not None:
            try:
                await self.redis_client.publish(self.channel(str(show_id)), payload)
            except aioredis.RedisError as exc:
                log.warning("event publish to redis failed show=%s err=%s", show_id, exc)
        if self.local_broadcaster is not None:
            try:
                await self.local_broadcaster(str(show_id), event)
            except Exception as exc:  # a broken socket must not break booking
                log.warning("local event broadcast failed show=%s err=%s", show_id, exc)
        return event
