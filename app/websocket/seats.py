"""GET /ws/shows/{show_id}/seats

Local sockets per show + one Redis Pub/Sub subscriber per watched show.
The same event can arrive via the in-process broadcaster and via Redis
(otherwise the publishing instance would double-send), so every event
carries an event_id and the manager deduplicates by it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from app.services.event_service import EventService
from app.services.seat_service import list_show_seats

log = logging.getLogger(__name__)
router = APIRouter(tags=["websockets"])


class ConnectionManager:
    def __init__(self):
        self.rooms: dict[str, set[WebSocket]] = {}
        self._seen: dict[str, OrderedDict[str, None]] = {}
        self._subscriber_tasks: dict[str, asyncio.Task] = {}

    async def broadcast(self, show_id: str, event: dict) -> None:
        event_id = event.get("event_id")
        if event_id:
            seen = self._seen.setdefault(show_id, OrderedDict())
            if event_id in seen:
                return
            seen[event_id] = None
            while len(seen) > 200:
                seen.popitem(last=False)
        dead = []
        for ws in list(self.rooms.get(show_id, set())):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.rooms.get(show_id, set()).discard(ws)

    def ensure_subscriber(self, show_id: str, app) -> None:
        task = self._subscriber_tasks.get(show_id)
        if task is not None and not task.done():
            return
        self._subscriber_tasks[show_id] = asyncio.create_task(self._subscribe(show_id, app))

    async def _subscribe(self, show_id: str, app) -> None:
        redis_client = app.state.redis_client
        pubsub = redis_client.pubsub()
        try:
            await pubsub.subscribe(EventService.channel(show_id))
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                try:
                    event = json.loads(message["data"])
                except (TypeError, ValueError):
                    continue
                await self.broadcast(show_id, event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("redis pubsub subscriber stopped show=%s err=%s", show_id, exc)
        finally:
            try:
                await pubsub.aclose()
            except Exception:
                pass

    async def disconnect(self, show_id: str, ws: WebSocket) -> None:
        room = self.rooms.get(show_id, set())
        room.discard(ws)
        if not room:
            task = self._subscriber_tasks.pop(show_id, None)
            if task is not None:
                task.cancel()


manager = ConnectionManager()


@router.websocket("/ws/shows/{show_id}/seats")
async def seat_updates(websocket: WebSocket, show_id: str):
    try:
        show_uuid = uuid.UUID(show_id)
    except ValueError:
        await websocket.close(code=4400)
        return
    session_factory = websocket.app.state.session_factory
    from app.models.catalog import Show

    async with session_factory() as db:
        exists = (await db.execute(select(Show.id).where(Show.id == show_uuid))).scalar_one_or_none()
    if exists is None:
        await websocket.close(code=4404)
        return

    await websocket.accept()
    manager.rooms.setdefault(show_id, set()).add(websocket)
    manager.ensure_subscriber(show_id, websocket.app)
    try:
        async with session_factory() as db:
            snapshot = await list_show_seats(db, websocket.app.state.lock_service, show_uuid)
        await websocket.send_json(
            {"event": "seat.snapshot", "show_id": show_id, "seats": snapshot["seats"]}
        )
    except Exception as exc:
        log.warning("seat snapshot failed show=%s err=%s", show_id, exc)
    try:
        while True:
            text = await websocket.receive_text()
            if text.strip().lower() == "ping":
                await websocket.send_json({"event": "pong", "show_id": show_id})
    except WebSocketDisconnect:
        pass
    finally:
        await manager.disconnect(show_id, websocket)
