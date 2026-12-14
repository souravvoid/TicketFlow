# Failure scenarios

Each row names the guard and the test that proves it. Test files:
`tests/unit/`, `tests/integration/`, `tests/concurrency/`.

| # | Scenario | Behaviour | Proof |
|---|---|---|---|
| 1 | Two users hold the same seat at once | Exactly one wins. Loser gets 409. | concurrency test_01, test_11 (HTTP) |
| 2 | Twenty users hold the same seat | Exactly one 201, nineteen 409, one hold row. | concurrency test_02 |
| 3 | Two users hold different seats | Both succeed. | concurrency test_03 |
| 4 | One user holds many seats | All locks carry the same owner token. | concurrency test_04 |
| 5 | One seat in a request is taken | 409. No partial locks. No hold row. (Lua all-or-nothing.) | concurrency test_05 |
| 6 | Hold expires before payment | Confirm returns 410 HOLD_EXPIRED. Seat can be held again. | concurrency test_06 |
| 7 | Two confirms for one hold at once | One booking, CONFIRMED. Loser payment refunded. Seats = 2 rows. | concurrency test_07 |
| 8 | Same webhook delivered twice (concurrent) | Applied once. One webhook record. Payment stays SUCCEEDED. | concurrency test_08, integration timeout test |
| 9 | Redis unavailable | Holds and seat reads return 503. No hold row is written. Fail closed. | concurrency test_09, integration redis test |
| 10 | DB asked for a duplicate CONFIRMED seat | PostgreSQL rejects with IntegrityError (partial unique index). Cancel frees the slot. | concurrency test_10 |
| 11 | Other user releases your hold | 403. Lock stays HELD. | integration ownership test |
| 12 | Payment declines (mock failure) | 402. Booking PAYMENT_FAILED. Hold stays ACTIVE. Retry succeeds on same booking. | integration retry test |
| 13 | Payment times out, webhook succeeds | Webhook finalises booking to CONFIRMED. | integration webhook test |
| 14 | Payment times out, webhook fails | Booking PAYMENT_FAILED. Hold window still open. | integration webhook-failure test |
| 15 | Webhook succeeds after hold expiry | Payment REFUNDED, booking EXPIRED. Event recorded with reason. | concurrency test_06b |
| 16 | Webhook signature invalid | 401. No state change. | integration signature test |
| 17 | Same Idempotency-Key resent | Same payment/booking returned. No second charge. | integration idempotency test |
| 18 | Cancel a confirmed booking | Seats free, payment REFUNDED, seat resellable. Second cancel is a no-op. | integration cancel test |
| 19 | Confirm a consumed hold again (serial) | Same booking returned (idempotent). | integration happy-path test |
| 20 | Validation errors (bad label, >4 seats, seat of another show) | 422 with VALIDATION_ERROR envelope. | integration validation test, unit tests |

## Invariants checked after races

```sql
SELECT show_id, seat_id, count(*) FROM booking_seats
WHERE state = 'CONFIRMED' GROUP BY 1, 2 HAVING count(*) > 1;  -- must be empty
```

`confirmed_seat_conflicts = 0` held in every concurrency test and after
each Locust phase.

## Known weak points (accepted for MVP)

- Identity is the `X-User-Id` header. Replace with verified auth (see README).
- If Redis is flushed mid-hold, locks vanish while hold rows remain.
  Confirm then fails with HOLD_NOT_OWNED (fail closed). Holds cannot be
  recreated from PostgreSQL alone; this is deliberate.
- The sweeper expires hold rows but cannot publish to clients that are
  not connected. Clients must treat snapshots as truth on reconnect.
