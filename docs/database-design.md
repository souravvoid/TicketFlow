# Database design

PostgreSQL 16 via SQLAlchemy 2.x (async, asyncpg). Migrations: Alembic.
The full DDL is generated from `app/models/`; see
`migrations/versions/*_initial_schema.py`.

## Tables

| Table | Purpose | Key constraints |
|---|---|---|
| `movies` | Film catalogue | — |
| `theatres` | Venue, city | — |
| `screens` | One screen of a theatre | UNIQUE(theatre_id, name) |
| `seats` | Physical seat of a screen | UNIQUE(screen_id, label) |
| `shows` | Movie on a screen at a time | FK movie, screen; price_cents |
| `seat_holds` | Temporary reservation | owner_token UNIQUE; expires_at; status |
| `bookings` | Buyer order for one hold | hold_id UNIQUE; UNIQUE(user_id, idempotency_key) |
| `booking_seats` | One row per seat in a booking | See partial index below |
| `payments` | One row per payment attempt | provider_ref UNIQUE; idempotency_key UNIQUE |
| `idempotency_records` | Dedupe for calls and webhooks | UNIQUE(scope, key, user_id); partial UNIQUE(provider_event_id) |

Seat labels are stored on the row (`A1`) and as structured fields
(`row_label`, `seat_number`) for ordering.

## The critical invariant

A seat must not have two active confirmed bookings for the same show.
The database enforces this rule. `booking_seats` denormalises `show_id` so
PostgreSQL can apply a partial unique index:

```sql
CREATE UNIQUE INDEX uq_confirmed_seat_per_show
  ON booking_seats (show_id, seat_id)
  WHERE state = 'CONFIRMED';
```

Application checks give fast errors. This index gives the guarantee.
Cancelling a booking sets its seat rows to `CANCELLED`. That frees the
index slot, so the seat can be sold again.

## Indexes (main ones)

- `shows(starts_at)`, `shows(movie_id, starts_at)`
- `seat_holds(user_id, status)`, `seat_holds(show_id, status, expires_at)` (sweeper)
- `bookings(show_id, status)`, `bookings(user_id, created_at)`
- `booking_seats(show_id, state)`
- `payments(booking_id, status)`, `payments(status)`

## Timestamps and enums

Every table has `created_at` / `updated_at` (`TIMESTAMPTZ`, server defaults).
Statuses are strings validated in Python:

- Booking: `PENDING_PAYMENT`, `CONFIRMED`, `EXPIRED`, `CANCELLED`, `PAYMENT_FAILED`
- Payment: `PENDING`, `SUCCEEDED`, `FAILED`, `REFUNDED`
- Hold: `ACTIVE`, `CONSUMED`, `RELEASED`, `EXPIRED`
- BookingSeat: `CONFIRMED`, `CANCELLED`, `RELEASED`

## Money

Amounts are integer minor units (`price_cents`, `total_amount_cents`) plus a
3-letter currency code. Never use floating point for money.

## What is not in PostgreSQL

Redis lock ownership and TTLs, waiting-room entries, and pub/sub messages.
PostgreSQL holds the durable hold record (labels, token, expiry) so a Redis
loss is detectable, not silent.
