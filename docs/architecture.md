# Architecture

TicketFlow is a modular monolith. One FastAPI process serves all HTTP and
WebSocket traffic. PostgreSQL stores durable facts. Redis stores short-lived
seat locks and waiting-room entries. No other infrastructure is used.

## Diagram

```text
                    +-------------------+
  Client  --------> |  FastAPI (1 proc) |
   HTTP/WS          |  REST + WebSocket |
                    +---------+---------+
                              |
              +---------------+---------------+
              |               |               |
        PostgreSQL        Redis          Mock pay-
        (bookings,        (seat locks,   ment provider
         payments,         pub/sub,       + webhooks
         holds)            waiting room)
```

## Request flow: hold then confirm

1. `POST /holds` checks the show and seats in PostgreSQL.
2. A Lua script in Redis sets all seat locks or none. Each lock key is
   `seat_lock:{show_id}:{seat_id}`. The value is a unique owner token.
   The TTL is 480 seconds (8 minutes) by default.
3. The service writes one `seat_holds` row and publishes `seat.held`.
4. `POST /bookings/confirm` re-checks lock ownership in Redis.
5. The mock provider outcome is recorded. A `FAILED` outcome keeps the hold.
   A `PENDING` outcome waits for a webhook.
6. One PostgreSQL transaction confirms the booking and its seats.
7. Only after that commit does the service release locks and publish
   `seat.confirmed`.

The PostgreSQL partial unique index `uq_confirmed_seat_per_show` is the
final guard. It allows at most one `CONFIRMED` booking seat per
`(show_id, seat_id)`.

## Real-time updates

`EventService.publish()` sends each event to two places:

- Redis Pub/Sub channel `show:{show_id}:events` (cross-instance).
- A local broadcaster callback (same instance, immediate delivery).

The WebSocket manager deduplicates events by `event_id` because the same
event can arrive by both paths. Replace the Redis publish internals with
Kafka later. Callers and the WebSocket payload do not change.

WebSocket messages are hints only. PostgreSQL and Redis lock state are the
source of truth. A client that connects receives a fresh snapshot.

## Module map

| Path | Responsibility |
|---|---|
| `app/main.py` | App factory, middleware, error envelope, lifespan |
| `app/core/` | Settings, engine, Redis Lua locks, errors, demo seed |
| `app/models/` | SQLAlchemy tables (`catalog`, `booking`, `payment`) |
| `app/schemas/` | Pydantic v2 request/response models |
| `app/api/` | Thin HTTP routers; logic lives in services |
| `app/services/` | Seat, hold, booking, payment, event, waiting-room logic |
| `app/websocket/` | Connection manager + Redis Pub/Sub subscriber |
| `migrations/` | Alembic (async, asyncpg) |

## Resource limits (8 GB dev machine)

- One Uvicorn worker. No Celery, Kafka, or extra containers.
- PostgreSQL: `shared_buffers=128MB`, `max_connections=25`, app pool 5+10.
- Redis: `maxmemory 128mb`, policy `noeviction`. Redis must never evict a
  seat-lock key. When memory is full, writes fail instead.
- Demo seed creates 200 seats and 2 shows. No large datasets.

## Failure behaviour (summary)

| Failure | Behaviour |
|---|---|
| Redis unavailable | Hold and confirm fail closed with 503. No unsafe reservation. |
| Holds expiring | `seat.expired` is published. The seat can be held again if still free. |
| Crash after DB commit, before lock release | Booking is already CONFIRMED in PostgreSQL. Leftover locks expire by TTL. Seat reads check PostgreSQL first. |
| Payment success after hold expiry | Payment is auto-refunded (mock). Booking becomes EXPIRED. The event is recorded. |
| Duplicate webhook | Deduplicated by `provider_event_id`. No double-apply. |

See `docs/failure-scenarios.md` for the full table and test references.
