from fastapi import Request

from app.core.config import Settings
from app.core.redis import SeatLockService, get_lock_service  # noqa: F401  (re-exported)
from app.services.event_service import EventService


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


async def get_lock_service_dep(request: Request) -> SeatLockService:
    return request.app.state.lock_service


def get_event_service(request: Request) -> EventService:
    return request.app.state.event_service


def get_current_user_id(request: Request) -> str:
    """MVP identity: X-User-Id header.

    Local-development stand-in for real auth. Replace with verified JWT/session
    claims before any real deployment; never trust this header from clients
    at the edge without an authenticating gateway.
    """
    return request.headers.get("x-user-id") or "demo-user"
