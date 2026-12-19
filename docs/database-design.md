# Database design

PostgreSQL 16 with SQLAlchemy 2.x async (asyncpg). Schema is defined in
`app/models/` and reproduced in the single Alembic revision
`migrations/versions/1824be3e03e3_initial_schema.py`.

## 1. Tables

| Table | Purpose | Key constraints |
|---|---|---|
| `movies` | Film catalogue | — |
| `theatres` | Venue, city | — |
| `screens` | Screen of a theatre | `UNIQUE(theatre_id, name)` |
| `seats` | Physical seat | `UNIQUE(screen_id, label)` |
| `shows` | Movie on a screen at a time | FK movie, screen; price_cents, currency |
| `seat_holds` | Temporary reservation | `owner_token` UNIQUE; expires_at; status; indexes on user/status and show/status/expires |
| `bookings` | Buyer order for one hold | `hold_id` UNIQUE; `UNIQUE(user_id, idempotency_key)` |
| `booking_seats` | One row per seat in a booking | `UNIQUE(booking_id, seat_id)`; partial unique index |
| `payments` | One row per attempt | `provider_ref` UNIQUE, `idempotency_key` UNIQUE |
| `idempotency_records` | Dedupe for calls and webhooks | `UNIQUE(scope, key, user_id)`; partial UNIQUE(provider_event_id) |

All tables have `created_at` and `updated_at` as `TIMESTAMPTZ` with server
defaults. Every primary key is a UUID generated in Python by `new_uuid()`.

## 2. Relationships

```mermaid
erDiagram
    MOVIES ||--o{ SHOWS : has
    THEATRES ||--o{ SCREENS : has
    SCREENS ||--o{ SEATS : contains
    SCREENS ||--o{ SHOWS : hosts
    SHOWS ||--o{ SEAT_HOLDS : has
    SHOWS ||--o{ BOOKINGS : has
    SEAT_HOLDS ||--o| BOOKINGS : consumed_by
    BOOKINGS ||--o{ BOOKING_SEATS : contains
    SEATS ||--o{ BOOKING_SEATS : appears_as
    BOOKINGS ||--o{ PAYMENTS : attempts
    SEAT_HOLDS ||--o{ PAYMENTS : attempts
```

Foreign keys use `ON DELETE CASCADE` for owned children and `ON DELETE SET NULL`
for optional hold links on bookings and payments.

## 3. The critical invariant

A seat must not have two active confirmed bookings for the same show.
`booking_seats` denormalises `show_id` so PostgreSQL can enforce this:

```sql
CREATE UNIQUE INDEX uq_confirmed_seat_per_show
  ON booking_seats (show_id, seat_id)
  WHERE state = 'CONFIRMED';
```

Application checks give fast errors; this index gives the guarantee.
Cancelling a booking sets its seat rows to `CANCELLED`, freeing the index slot
for resale.

## 4. Transaction boundaries

- `create_hold()`: one transaction inserts the `seat_holds` row after Redis
  acquisition. A commit failure rolls back and releases the locks.
- `create_payment_attempt()`: one transaction inserts the payment; an
  `IntegrityError` on the idempotency key returns the existing row.
- `_finalize_in_tx()`: mutates booking, hold and seats; the caller commits once.
  `SELECT ... FOR UPDATE` on the booking row serialises duplicate confirms.
- `handle_payment_webhook()`: finalisation and the webhook dedupe row are
  committed together where possible.
- `get_db()` yields a session and rolls back on an uncaught exception; service
  functions commit explicitly.

## 5. Money and status values

Amounts are integer minor units (`price_cents`, `total_amount_cents`) with a
three-letter currency code. No floating point is used for money.

| Field | Values |
|---|---|
| `seat_holds.status` | `ACTIVE`, `CONSUMED`, `RELEASED`, `EXPIRED` |
| `bookings.status` | `PENDING_PAYMENT`, `CONFIRMED`, `EXPIRED`, `CANCELLED`, `PAYMENT_FAILED` |
| `booking_seats.state` | `CONFIRMED`, `CANCELLED`, `RELEASED` |
| `payments.status` | `PENDING`, `SUCCEEDED`, `FAILED`, `REFUNDED` |

Statuses are plain strings validated in Python, not database enums.

## 6. Indexes

- `shows(starts_at)`, `shows(movie_id, starts_at)`
- `seat_holds(user_id, status)`, `seat_holds(show_id, status, expires_at)`
- `bookings(show_id, status)`, `bookings(user_id, created_at)`, unique `hold_id`
- `booking_seats(show_id, state)`, unique partial index above
- `payments(booking_id, status)`, `payments(status)`
- `idempotency_records(scope, key, user_id)` and partial `provider_event_id`

## 7. What is not in PostgreSQL

Redis lock ownership and TTLs, waiting-room entries and pub/sub messages. The
durable hold row makes a Redis loss detectable rather than silent, but it does
not reconstruct locks. Audit finding: a stale ACTIVE hold row can coexist with
an expired Redis lock; see `docs/concurrency-control.md`.

## 8. Idempotency storage gap

`idempotency_records.request_hash` exists in the schema but is never written
by any service. A key is therefore not bound to a request payload.
`payments.idempotency_key` is globally unique rather than scoped per user;
the audit confirmed a cross-user collision on `POST /payments`.
