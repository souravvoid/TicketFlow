# Concurrency control

This document explains how TicketFlow prevents two users from booking the same
seat, where the guarantees come from, and where they stop. All code references
were checked against the source on 19 December 2026.

## 1. Why race conditions occur

A booking is a read-then-write sequence: read seat state, decide it is free,
then write a reservation. Two requests can both read "free" before either
writes. Application-level checks cannot close that window because they run
outside the transaction that performs the write.

## 2. Why application checks are insufficient

`create_hold()` in `app/services/hold_service.py` calls
`confirmed_labels(db, show_id)` before acquiring locks. That check is a fast
path for a friendly error. It is not the guarantee: a second process can pass
the same check at the same moment. The guarantee is Redis atomicity for the
lock and the PostgreSQL partial unique index for the final booking row.

## 3. Redis Lua acquisition

`ACQUIRE_LUA` in `app/core/redis.py`:

```lua
for i = 1, #KEYS do
  if redis.call('EXISTS', KEYS[i]) == 1 then return 0 end
end
for i = 1, #KEYS do
  redis.call('SET', KEYS[i], ARGV[1], 'NX', 'EX', ARGV[2])
end
return 1
```

Redis executes a Lua script without interleaving other commands. The
`EXISTS` pass plus `SET NX EX` means a multi-seat hold is all-or-nothing from
the perspective of every other caller. Callers receive `1` (acquired) or `0`
(acquisition failed); a failure returns HTTP 409 with `SEAT_UNAVAILABLE`.

Key format: `seat_lock:{show_id}:{seat_label}`. Value: a per-hold random owner
token. TTL: `TICKETFLOW_HOLD_TTL_SECONDS`, default 480.

## 4. TTL semantics

- `SET ... EX 480` starts the Redis countdown at acquisition.
- The database row stores `expires_at = utcnow() + 480s`.
- `GET /holds/{id}` reports `remaining_seconds` from the **Redis TTL** via
  `SEATLOCK` `TTL` pipes, not from the client or database clock
  (`hold_service.get_hold`).
- `noeviction` is configured in `docker-compose.yml` so Redis never evicts a
  lock key. When memory is full, writes fail and the API returns 503.

## 5. Ownership verification

`VERIFY_LUA` compares the stored value with the owner token for every key.
`RELEASE_LUA` deletes a key only when the token matches. This prevents a user
from releasing or confirming a hold they do not own. Confirm calls
`locks.verify()` in `_validate_hold_for_checkout`
(`app/services/booking_service.py:90`) and again implicitly before finalising.

## 6. PostgreSQL transaction boundary

`_finalize_in_tx()` mutates the booking, consumes the hold and inserts
`BookingSeat` rows. The caller commits in one transaction
(`app/services/booking_service.py:247-258`):

1. `SELECT ... FOR UPDATE` on the booking row serialises duplicate confirms of
   the same hold.
2. If the booking is already `CONFIRMED`, the duplicate payment is refunded and
   a 409 is returned.
3. Otherwise the booking becomes `CONFIRMED`, the hold `CONSUMED`, and seat rows
   are inserted with state `CONFIRMED`.
4. Locks are released only **after** the commit.

## 7. The partial unique index

```sql
CREATE UNIQUE INDEX uq_confirmed_seat_per_show
  ON booking_seats (show_id, seat_id)
  WHERE state = 'CONFIRMED';
```

Defined in `app/models/booking.py` and reproduced in the Alembic migration
`1824be3e03e3_initial_schema.py`. If two different holds somehow both reach
finalisation for one seat, the second `INSERT` raises `IntegrityError`. The
service catches it, refunds the losing payment, marks the booking
`PAYMENT_FAILED` and returns 409 (`_compensate_seat_conflict`).

Cancelling a booking flips its seat rows to `CANCELLED`, freeing the index slot
so the seat can be sold again.

## 8. HTTP 409 behaviour

| Situation | Code | Path |
|---|---|---|
| Lock already held | `SEAT_UNAVAILABLE` | `create_hold` |
| Seat already confirmed in DB | `SEAT_UNAVAILABLE` | `create_hold`, `_validate_hold_for_checkout` |
| Locks no longer owned | `HOLD_NOT_OWNED` | `_validate_hold_for_checkout` |
| Lost race after payment | `SEAT_CONFLICT` | `_process_and_finalize` compensation |
| Invalid state transition | `INVALID_STATE_TRANSITION` | `assert_transition` |

## 9. What happens when a hold expires

- Lazy path: `expire_hold_if_needed()` marks an `ACTIVE` hold `EXPIRED` when
  touched after `expires_at` and publishes `seat.expired`.
- Sweeper: `_sweeper` in `app/main.py` calls `expire_stale_holds()` every
  `hold_sweeper_interval_seconds` (default 15; 0 disables it), in batches of
  100.
- Redis keys expire independently by TTL.

## 10. Redis/PostgreSQL consistency limits

These are real, not theoretical:

1. **Two ACTIVE hold rows can coexist for one seat.** Audit probe: with
   `hold_ttl_seconds=1`, the Redis key expired after 1.3 s while the database
   row still read `ACTIVE`; a second user acquired the seat and a second ACTIVE
   row was inserted. No double *booking* occurs because confirm checks lock
   ownership and the partial index, but the hold table is momentarily
   inconsistent. The sweeper will eventually mark the first row `EXPIRED`.
2. **Orphan locks** can exist if the process crashes after Redis acquisition
   but before the hold row commit. They expire by TTL. No booking can use them
   because confirm needs a hold row with a matching owner token.
3. **Lock release after DB commit can fail.** `_release_locks_quietly()` logs
   the failure and lets TTL expire the key; seat reads check PostgreSQL first.
4. **No distributed transaction.** Redis and PostgreSQL are never atomic
   together. The system is designed so that every partial state fails closed
   or expires harmlessly, not so that the two stores agree at every instant.

## 11. Evidence

- Committed concurrency tests: 12 passed on 19 Dec 2026.
- Ad-hoc audit probe (not committed): 100 users released simultaneously for one
  seat produced exactly 1 acquisition and 99 HTTP 409 responses, with
  `confirmed_seat_conflicts = 0`.
- Overlapping sets `[A1,A2]`, `[A2,A3]`, `[A3,A4]` produced 201, 409, 201 with
  no overlap in locked keys.
- Confirm-at-expiry probe with 20 concurrent requests produced 1 confirmed
  booking, 14 conflicts, 5 expiries and 0 database conflicts.
- Load phases 50-500 users reported 0 double bookings after manual SQL checks;
  no committed script reproduces those checks from the CSVs.
