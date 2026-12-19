"""TicketFlow FastAPI application factory.

Single process (low-RAM dev constraint): `uvicorn app.main:app` with one
worker. Horizontal scaling later = more processes behind a balancer; Redis
locks and the PostgreSQL partial index keep the invariant across instances.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.api import bookings, holds, movies, payments, shows, waiting_room
from app.core.config import Settings
from app.core.database import make_engine, make_session_factory
from app.core.errors import ApiError
from app.core.redis import SeatLockService, make_redis_client
from app.core.seed import seed_demo_data
from app.schemas.system import HealthOut, ReadyOut
from app.services.event_service import EventService
from app.services.hold_service import reconcile_stale_holds
from app.websocket.seats import manager as ws_manager
from app.websocket.seats import router as websocket_router

log = logging.getLogger(__name__)


async def _sweeper(app: FastAPI) -> None:
    interval = app.state.settings.hold_sweeper_interval_seconds
    if interval <= 0:
        return
    while True:
        await asyncio.sleep(interval)
        try:
            async with app.state.session_factory() as db:
                await reconcile_stale_holds(db, app.state.lock_service, app.state.event_service)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("hold sweeper iteration failed err=%s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    sweeper_task = asyncio.create_task(_sweeper(app))
    if app.state.settings.seed_demo_data:
        try:
            await seed_demo_data(app.state.session_factory)
        except Exception as exc:
            log.warning("demo seed skipped err=%s", exc)
    yield
    sweeper_task.cancel()
    try:
        await sweeper_task
    except asyncio.CancelledError:
        pass
    await app.state.redis_client.aclose()
    await app.state.engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    redis_client = make_redis_client(
        settings.redis_url, settings.redis_socket_connect_timeout, settings.redis_socket_timeout
    )
    lock_service = SeatLockService(redis_client, settings.hold_ttl_seconds)
    event_service = EventService(redis_client, local_broadcaster=ws_manager.broadcast)

    app = FastAPI(
        title="TicketFlow",
        version="0.1.0",
        description="High-concurrency ticket booking MVP. See docs/ for architecture and failure handling.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.redis_client = redis_client
    app.state.lock_service = lock_service
    app.state.event_service = event_service
    app.state.ws_manager = ws_manager

    @app.middleware("http")
    async def correlation_middleware(request: Request, call_next):
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
        request.state.request_id = request_id
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        log.info(
            "req id=%s method=%s path=%s status=%s ms=%.1f",
            request_id, request.method, request.url.path, response.status_code,
            (time.perf_counter() - start) * 1000,
        )
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {"code": exc.code, "message": exc.message},
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": {"code": "VALIDATION_ERROR", "message": "Request validation failed.", "details": jsonable_encoder(exc.errors())},
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):
        log.exception("unhandled error path=%s", request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "INTERNAL_ERROR", "message": "Internal server error."},
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.get("/health", response_model=HealthOut, tags=["system"])
    async def health():
        return HealthOut(status="ok")

    @app.get("/ready", response_model=ReadyOut, tags=["system"])
    async def ready():
        db_status, redis_status = "error", "error"
        try:
            async with session_factory() as db:
                await db.execute(text("SELECT 1"))
            db_status = "ok"
        except Exception as exc:
            log.warning("readiness db check failed err=%s", exc)
        try:
            await redis_client.ping()
            redis_status = "ok"
        except Exception as exc:
            log.warning("readiness redis check failed err=%s", exc)
        ready_ok = db_status == "ok" and redis_status == "ok"
        body = ReadyOut(status="ready" if ready_ok else "not_ready", database=db_status, redis=redis_status)
        return JSONResponse(status_code=200 if ready_ok else 503, content=body.model_dump(mode="json"))

    api_prefix = "/api/v1"
    app.include_router(movies.router, prefix=api_prefix)
    app.include_router(shows.router, prefix=api_prefix)
    app.include_router(holds.router, prefix=api_prefix)
    app.include_router(bookings.router, prefix=api_prefix)
    app.include_router(payments.router, prefix=api_prefix)
    app.include_router(waiting_room.router, prefix=api_prefix)
    app.include_router(websocket_router)
    return app


app = create_app()
