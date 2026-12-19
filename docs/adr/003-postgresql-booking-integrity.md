# ADR 003: PostgreSQL enforces confirmed-seat uniqueness

Status: Accepted (MVP).

## Context

Redis locks can expire. Processes can crash between the Redis check and
the PostgreSQL commit. Application-level checks alone cannot prove the
invariant "one confirmed booking per (show, seat)".

## Decision

- `booking_seats` carries a denormalised `show_id`.
- A partial unique index guards the invariant at the database level:

```sql
CREATE UNIQUE INDEX uq_confirmed_seat_per_show
  ON booking_seats (show_id, seat_id) WHERE state = 'CONFIRMED';
```

- Cancelling flips seat rows to `CANCELLED`, which frees the index slot.
- Booking finalisation locks the booking row first, so concurrent
  duplicate confirms of one hold serialise. Different holds racing for
  one seat are stopped by this index; the loser payment is refunded.
- Money is integer minor units. Idempotency keys are unique per user.

## Alternatives considered

| Option | Why rejected |
|---|---|
| Check-then-insert in app code | Races under concurrency. Two tx can both pass the check. |
| Unique constraint on (show_id, seat_id) without partial | Blocks resale after cancellation. Partial index solves this. |
| Serialisable isolation everywhere | Heavier; still does not express this invariant as cleanly. |

## Consequences

- (+) The invariant holds even if Redis, a worker, or a webhook misbehaves.
- (+) Test 10 proves rejection and resale-after-cancel directly in SQL.
- (−) `show_id` is duplicated on `booking_seats`. Keep it in sync in one
  place only: `_finalize_in_tx`.

## Trade-offs

The partial index protects only rows with `state = 'CONFIRMED'`. Any future
code path that writes a different state for a live seat must be audited. The
database cannot prevent two ACTIVE hold rows for one seat; that consistency
gap is handled by Redis ownership checks and documented in
`docs/concurrency-control.md`.

## Implementation references

- `app/models/booking.py` — `BookingSeat.__table_args__`,
  `uq_confirmed_seat_per_show`, `uq_booking_seat_once_per_booking`.
- `migrations/versions/1824be3e03e3_initial_schema.py` — index creation.
- `app/services/booking_service.py` — `_finalize_in_tx`,
  `_compensate_seat_conflict`, `SELECT ... FOR UPDATE` in
  `_process_and_finalize` and `handle_payment_webhook`.
- Tests: `tests/concurrency/test_concurrency.py` `test_07`, `test_08`,
  `test_10`, `assert_no_confirmed_conflicts`.
