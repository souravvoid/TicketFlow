# Booking lifecycle

## States

```text
Hold:    ACTIVE -> CONSUMED | RELEASED | EXPIRED
Booking: PENDING_PAYMENT -> CONFIRMED -> CANCELLED
                     \-> PAYMENT_FAILED -> PENDING_PAYMENT (retry in hold window)
                     \-> EXPIRED | CANCELLED
Payment: PENDING -> SUCCEEDED | FAILED
                \-> SUCCEEDED -> REFUNDED (compensation or cancel)
```

Transition rules live in `ALLOWED_BOOKING_TRANSITIONS`
(`app/services/booking_service.py`) and are unit-tested.

## Step by step

1. User calls `POST /holds`. Redis Lua acquires all locks or none.
2. One `seat_holds` row is written. Status: `ACTIVE`.
3. User calls `POST /bookings/confirm` with the hold ID.
4. The server checks, in order:
   - Caller owns the hold (`X-User-Id` matches).
   - Hold is ACTIVE and not past `expires_at`. Expired holds become EXPIRED.
   - Every Redis lock still carries this hold's owner token.
   - No seat is already CONFIRMED in PostgreSQL.
5. A booking row is created or reused. Status: `PENDING_PAYMENT`.
   One booking exists per hold (`hold_id` is unique).
6. A payment attempt row is created and the mock provider outcome applied.
   - `FAILED`: booking becomes `PAYMENT_FAILED`. The hold stays ACTIVE.
     The user may retry payment inside the hold window.
   - `timeout`: payment stays `PENDING`. Booking stays `PENDING_PAYMENT`.
     A webhook settles it later.
   - `SUCCEEDED`: step 7 runs.
7. Finalise (one PostgreSQL transaction):
   - Lock the booking row (`SELECT ... FOR UPDATE`, `populate_existing`).
     Concurrent duplicate confirms serialise here.
   - If already CONFIRMED, refund this duplicate attempt and stop.
   - Set booking `CONFIRMED`, hold `CONSUMED`, insert booking seats.
   - Commit. The partial unique index rejects a seat conflict.
8. After commit: release locks (owner-token checked), publish
   `seat.confirmed` per seat.

## Webhook path

A verified webhook (`SUCCEEDED`) follows the same checks as step 7.
Success alone never confirms a booking:

| Situation on webhook SUCCEEDED | Result |
|---|---|
| Hold valid, locks owned | Booking CONFIRMED, locks released |
| Hold expired or locks lost | Payment REFUNDED, booking EXPIRED, event recorded |
| Seat already confirmed by another booking | Payment REFUNDED, booking PAYMENT_FAILED |
| Redis unavailable during check | Payment stays SUCCEEDED-pending-reconciliation, booking stays PENDING_PAYMENT, event recorded. Nothing is lost or confirmed blind. |
| Booking already CONFIRMED | No change. Event recorded as already applied. |
| Duplicate `event_id` | `{"duplicate": true}`, HTTP 200, no state change |

## Cancel

Owner only. `CONFIRMED -> CANCELLED`: seat rows flip to `CANCELLED` (the
partial index slot frees), succeeded payments become `REFUNDED`, and
`seat.released` is published. Cancelling twice returns the same booking.

## Crash windows (Redis vs PostgreSQL are not one transaction)

| Crash point | State after crash | Recovery |
|---|---|---|
| After lock acquire, before hold row commit | Locks exist, no hold row | Locks expire by TTL (max 480 s). No booking can use them: confirm needs the hold row + token match. |
| After payment SUCCEEDED commit, before finalise commit | Payment SUCCEEDED, booking PENDING_PAYMENT | Retry confirm with same idempotency key reuses the decided attempt and finalises. Or a webhook finalises it. |
| After finalise commit, before lock release | Booking CONFIRMED, locks still held | Seat reads check PostgreSQL first, so the seat shows CONFIRMED. Locks expire by TTL. |
| After finalise commit, before event publish | Clients miss one event | Clients reconnect and receive a snapshot. Events are hints, not truth. |

Hold expiry is checked lazily on every touch and by a single sweeper task
(`hold_sweeper_interval_seconds`, default 15 s; 0 disables it).
