# Architecture

TicketFlow is a modular monolith. One FastAPI process serves HTTP and
WebSocket traffic. PostgreSQL stores durable facts. Redis stores short-lived
seat locks, waiting-room entries and pub/sub messages. No other
infrastructure is used: Kafka and any external broker are **not implemented**.

## 1. High-level architecture

Solid arrows are implemented; dashed arrows are proposals only.

```mermaid
flowchart TB
    Client["Client (HTTP / WS)"] --> API["FastAPI app<br/>lifespan, middleware,<br/>routers, services"]
    API --> PG[("PostgreSQL 16<br/>movies, shows, seats,<br/>holds, bookings,<br/>payments, idempotency")]
    API --> R[("Redis 7<br/>seat locks<br/>waiting sets<br/>pub/sub")]
    API --> Mock["Mock payment provider<br/>in-process"]
    R -.->|proposed broker swap| K["Kafka / external broker<br/>NOT IMPLEMENTED"]
    API -.->|proposed async transport| K
```

## 2. Module map

| Path | Responsibility |
|---|---|
| `app/main.py` | App factory, middleware, error envelope, lifespan, sweeper |
| `app/api/` | Thin HTTP routers and dependency providers |
| `app/core/` | Settings, engine, Redis Lua locks, errors, demo seed |
| `app/models/` | SQLAlchemy tables (catalog, booking, payment) |
| `app/schemas/` | Pydantic v2 request/response models |
| `app/services/` | Seat, hold, booking, payment, event, waiting-room logic |
| `app/websocket/` | Connection manager and Redis pub/sub subscriber |
| `migrations/` | Alembic (async, asyncpg), one initial revision |

## 3. Request flow: hold then confirm

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI
    participant R as Redis
    participant P as PostgreSQL
    C->>A: POST /api/v1/holds
    A->>P: show + seats + confirmed labels
    A->>R: ACQUIRE_LUA (NX EX 480, owner token)
    R-->>A: 1 or 0
    A->>P: INSERT seat_holds (ACTIVE)
    A-->>C: 201 HoldOut
    C->>A: POST /api/v1/bookings/confirm
    A->>R: VERIFY_LUA (owner token)
    A->>P: validate hold, create/reuse booking
    A->>A: mock payment scenario
    A->>P: SELECT booking FOR UPDATE
    A->>P: CONFIRMED + BookingSeat rows (one tx)
    A->>R: RELEASE_LUA (after commit)
    A-->>C: 201 BookingOut
```

Redis and PostgreSQL do not share a transaction. The partial unique index on
`booking_seats(show_id, seat_id) WHERE state = 'CONFIRMED'` is the final guard.

## 4. Seat reservation sequence

```mermaid
sequenceDiagram
    participant U as User
    participant S as HoldService
    participant L as SeatLockService (Lua)
    participant E as EventService
    U->>S: create_hold(show, labels)
    S->>S: validate labels, max 4, show exists
    S->>S: check PostgreSQL confirmed labels
    S->>L: acquire(keys, token, 480)
    alt any key exists
        L-->>S: 0
        S-->>U: 409 SEAT_UNAVAILABLE
    else all free
        L-->>S: 1
        S->>S: INSERT SeatHold, commit
        S->>E: publish seat.held per label
        S-->>U: 201 HoldOut
    end
```

## 5. Payment webhook sequence

```mermaid
sequenceDiagram
    participant P as Provider (mock)
    participant A as POST /webhooks/payments
    participant V as HMAC verify
    participant B as handle_payment_webhook
    participant D as PostgreSQL
    participant R as Redis
    P->>A: signed raw body
    A->>V: compare_digest(HMAC-SHA256)
    alt invalid
        A-->>P: 401
    else valid
        A->>B: WebhookPayload
        B->>D: lookup event_id dedupe
        B->>D: payment + booking
        B->>R: VERIFY_LUA owner token
        alt hold valid and owned
            B->>D: CONFIRMED + seats + dedupe row (one tx)
            B->>R: RELEASE_LUA
        else expired / not owned / seat conflict
            B->>D: REFUNDED payment, EXPIRED / PAYMENT_FAILED booking
        end
        A-->>P: 200 WebhookResponse
    end
```

## 6. Hold expiration sequence

```mermaid
sequenceDiagram
    participant T as Time / sweeper
    participant H as HoldService
    participant D as PostgreSQL
    participant E as EventService
    participant R as Redis
    Note over R: lock key TTL expires independently
    T->>H: expire_stale_holds() every 15s (or lazy touch)
    H->>D: ACTIVE holds past expires_at -> EXPIRED
    H->>E: publish seat.expired per label
    D-->>H: committed
```

## 7. Event flow

`EventService.publish()` sends each event to Redis Pub/Sub channel
`show:{show_id}:events` (cross-instance) and to a local broadcaster callback
(same instance). The WebSocket manager deduplicates by `event_id` because both
paths can deliver the same event. Events are UI hints; PostgreSQL and Redis
lock state are authoritative. See `docs/websocket-events.md`.

## 8. Failure boundaries

| Failure | Behaviour |
|---|---|
| Redis unavailable | Hold, seat read and waiting room fail closed with 503 |
| Hold expired | Confirm returns 410; seat can be held again |
| Crash after DB commit, before lock release | Booking confirmed in DB; locks expire by TTL; reads trust DB |
| Payment success after expiry | Mock payment refunded, booking EXPIRED, event recorded |
| Duplicate webhook | Deduplicated by `provider_event_id` |
| Redis event publish fails | Logged only; booking is unaffected |

See `docs/failure-scenarios.md` for the full table and test references.

## 9. Resource limits (8 GB dev machine)

- One Uvicorn worker. No Celery, Kafka or extra containers.
- PostgreSQL: `shared_buffers=128MB`, `max_connections=25`, app pool 5+10.
- Redis: 128 MB with `noeviction`; lock keys are never evicted.
- Demo seed: 200 seats across 2 shows.

## 10. Consistency guarantees and limits

Guarantees: at most one `CONFIRMED` booking seat per `(show_id, seat_id)`;
holds are owned by token; a failed multi-seat acquisition leaves no partial
locks; Redis outages never produce an unsafe reservation.

Limits: Redis and PostgreSQL are not atomic together. A stale ACTIVE hold row
can coexist with an expired Redis lock (verified in audit). The WebSocket and
waiting-room in-process state is not shared across workers. Full detail in
`docs/concurrency-control.md`.
