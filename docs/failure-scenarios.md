# Failure scenarios

Each row names the guard and the test that proves it. Test files:
`tests/unit/`, `tests/integration/`, `tests/concurrency/`. All 37 tests passed
on 19 December 2026 against a dedicated test database.

| # | Scenario | Behaviour | Proof |
|---|---|---|---|
| 1 | Two users hold same seat at once | Exactly one wins, loser gets 409 | concurrency `test_01`, `test_http_level_concurrent_holds` |
| 2 | Twenty users hold same seat | One 201, nineteen 409, one hold row | concurrency `test_02` |
| 3 | Two users hold different seats | Both succeed | concurrency `test_03` |
| 4 | One user holds many seats | All locks carry the same owner token | concurrency `test_04` |
| 5 | One seat in a request is taken | 409, no partial locks, no hold row | concurrency `test_05` |
| 6 | Hold expires before payment | Confirm 410; seat can be held again | concurrency `test_06` |
| 7 | Two confirms for one hold at once | One booking, CONFIRMED; loser payment refunded | concurrency `test_07` |
| 8 | Same webhook delivered twice concurrently | Applied once; one dedupe row | concurrency `test_08`, integration timeout test |
| 9 | Redis unavailable | Holds and seat reads 503, no hold row | concurrency `test_09`, integration Redis-down test |
| 10 | DB asked for duplicate CONFIRMED seat | `IntegrityError`; cancel frees slot | concurrency `test_10` |
| 11 | Other user releases your hold | 403, lock stays HELD | integration ownership test |
| 12 | Payment declines | 402, PAYMENT_FAILED, hold stays active; retry succeeds | integration retry test |
| 13 | Payment times out, webhook succeeds | Webhook finalises to CONFIRMED | integration webhook test |
| 14 | Payment times out, webhook fails | Booking PAYMENT_FAILED, hold window open | integration webhook-failure test |
| 15 | Webhook succeeds after expiry | Payment REFUNDED, booking EXPIRED, reason recorded | concurrency `test_06b` |
| 16 | Webhook signature invalid | 401, no state change | integration signature test |
| 17 | Same Idempotency-Key resent | Same payment/booking returned | integration idempotency test |
| 18 | Cancel a confirmed booking | Seats free, payment REFUNDED, resellable; second cancel no-op | integration cancel test |
| 19 | Confirm consumed hold again serially | Same booking returned | integration happy-path test |
| 20 | Validation errors | 422 with `VALIDATION_ERROR` envelope | integration validation + unit tests |

## Invariants checked after races

```sql
SELECT show_id, seat_id, count(*) FROM booking_seats
WHERE state = 'CONFIRMED' GROUP BY 1, 2 HAVING count(*) > 1;  -- must be empty
```

`confirmed_seat_conflicts = 0` held in every concurrency test. The load report
states the same check after each phase, but no committed script reproduces it
from the Locust CSVs.

## Additional audit probes (executed, not committed)

| Probe | Result |
|---|---|
| 100 users, one seat, released together | 1 acquisition, 99 × 409, 0 conflicts |
| Overlapping sets `[A1,A2]`, `[A2,A3]`, `[A3,A4]` | 201 / 409 / 201, no overlapping locks |
| Redis TTL expiry vs DB hold row | Second user acquired seat while first DB row still `ACTIVE` |
| 20 confirms at expiry boundary | 1 confirmed, 14 × 409, 5 × 410, 0 conflicts |
| Same confirm key, changed payload | Original booking returned; payload difference ignored |
| Two users, same payment key | Both received the first user's payment row |

## Known weak points

- Identity is the `X-User-Id` header.
- Redis flushed mid-hold leaves hold rows without locks; confirm fails closed.
- The sweeper expires hold rows but cannot notify disconnected clients;
  reconnecting clients receive a snapshot.
- `reconciliation_required_redis_unavailable` webhooks are recorded but no
  automated reconciliation worker consumes them.
- A stale ACTIVE hold row can coexist with an expired Redis lock.
- Payment idempotency keys are global, and request payloads are not bound to
  keys. See `docs/security.md`.
