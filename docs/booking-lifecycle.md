# Booking lifecycle

## 1. States

```text
Hold:    ACTIVE -> CONSUMED | RELEASED | EXPIRED
Booking: PENDING_PAYMENT -> CONFIRMED -> CANCELLED
                        \-> PAYMENT_FAILED -> PENDING_PAYMENT (retry in hold window)
                        \-> EXPIRED | CANCELLED
Payment: PENDING -> SUCCEEDED | FAILED
                 \-> SUCCEEDED -> REFUNDED (compensation or cancel)
```

Transition rules live in `ALLOWED_BOOKING_TRANSITIONS` in
`app/services/booking_service.py` and are unit-tested in
`tests/unit/test_validation.py`.

## 2. Complete flow

```mermaid
stateDiagram-v2
    [*] --> HoldActive: POST /holds
    HoldActive --> HoldConsumed: confirm succeeds
    HoldActive --> HoldReleased: DELETE /holds/{id}
    HoldActive --> HoldExpired: TTL / sweeper / lazy touch
    HoldActive --> BookingPending: POST /bookings/confirm
    BookingPending --> Confirmed: mock success
    BookingPending --> PaymentFailed: mock decline
    PaymentFailed --> BookingPending: retry within hold
    BookingPending --> AwaitingWebhook: mock timeout
    AwaitingWebhook --> Confirmed: webhook SUCCEEDED, checks pass
    AwaitingWebhook --> Expired: late success after expiry
    Confirmed --> Cancelled: POST /bookings/{id}/cancel
```

## 3. Step by step

1. `POST /holds` validates the show and seats, then a Lua script acquires all
   seat locks or none.
2. One `seat_holds` row is written with status `ACTIVE` and an owner token.
3. `POST /bookings/confirm` checks, in order: caller owns the hold; hold is
   ACTIVE and not past `expires_at`; each Redis lock still carries this hold's
   owner token; no seat is already `CONFIRMED` in PostgreSQL.
4. A booking row is created or reused. `hold_id` is unique, so one booking per
   hold. Status: `PENDING_PAYMENT`.
5. A payment attempt is created and the mock scenario applied:
   - `FAILED` → booking `PAYMENT_FAILED`, hold stays `ACTIVE`, retry possible;
   - `timeout` → payment `PENDING`, booking `PENDING_PAYMENT`, webhook settles;
   - `SUCCEEDED` → step 6.
6. Finalisation in one PostgreSQL transaction: `SELECT ... FOR UPDATE` on the
   booking row; if already `CONFIRMED`, refund the duplicate attempt; otherwise
   set booking `CONFIRMED`, hold `CONSUMED`, insert `BookingSeat` rows. The
   partial unique index rejects a seat conflict.
7. After commit: release locks with an owner-token check and publish
   `seat.confirmed` events.

## 4. Webhook path

A verified webhook follows the same checks as step 6. Success alone never
confirms a booking.

| Situation on webhook `SUCCEEDED` | Result |
|---|---|
| Hold valid, locks owned, seats free | Booking `CONFIRMED`, locks released |
| Hold expired or locks lost | Payment `REFUNDED`, booking `EXPIRED`, reason recorded |
| Seat already confirmed by another booking | Payment `REFUNDED`, booking `PAYMENT_FAILED` |
| Redis unavailable during check | Payment stays `SUCCEEDED` with event recorded for reconciliation; booking stays `PENDING_PAYMENT` |
| Booking already `CONFIRMED` | No change; event recorded as `booking_already_confirmed` |
| Duplicate `event_id` | `{"duplicate": true}`, HTTP 200, no state change |

## 5. Cancel

Owner only. `CONFIRMED -> CANCELLED` flips seat rows to `CANCELLED`, which frees
the partial-index slot; succeeded payments become `REFUNDED`; `seat.released`
is published. A repeat cancel returns the same booking.

## 6. Expiry

- Lazy expiry on any touch of an `ACTIVE` hold past `expires_at`.
- Sweeper task in `app/main.py` every 15 seconds by default; `0` disables it.
- Redis lock TTL expires independently.

Audit finding: after the Redis TTL expires but before the database row is
touched, a second user can acquire the seat while the first hold row is still
`ACTIVE`. Two ACTIVE rows can coexist briefly. Confirm still fails closed for
the stale hold because it checks lock ownership, and the partial index
prevents a double booking. See `docs/concurrency-control.md`.

## 7. Crash windows

Redis and PostgreSQL are not one transaction.

| Crash point | State after crash | Recovery |
|---|---|---|
| After lock acquire, before hold row commit | Locks exist, no hold row | Locks expire by TTL; confirm needs a hold row and token |
| After payment `SUCCEEDED` commit, before finalise commit | Payment SUCCEEDED, booking PENDING | Retry with same key reuses the decided attempt, or webhook finalises |
| After finalise commit, before lock release | Booking CONFIRMED, locks still held | Seat reads check PostgreSQL first; locks expire by TTL |
| After finalise commit, before event publish | Clients miss one event | Reconnect receives a snapshot; events are hints, not truth |

Search `docs/failure-scenarios.md` for the test that documents each path.
