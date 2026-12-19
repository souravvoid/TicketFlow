# Payment workflow

Payments in TicketFlow are a mock. No money moves. The workflow exists to
exercise state transitions, retries, webhooks and compensation.

## 1. Payment model

One `Payment` row per attempt. Statuses: `PENDING`, `SUCCEEDED`, `FAILED`,
`REFUNDED`. A booking may have many attempts; the winner is the one whose
payment is `SUCCEEDED` at finalisation.

## 2. Scenarios

`payment_scenario` is a client-controlled test switch with three values:

| Scenario | Mock outcome | Booking effect |
|---|---|---|
| `success` | `SUCCEEDED` | Finalise immediately |
| `failure` | `FAILED` | Booking `PAYMENT_FAILED`; hold stays ACTIVE |
| `timeout` | `PENDING` with reason `provider_timeout` | Booking `PENDING_PAYMENT`; await webhook |

A real provider must never let the client choose the outcome. This field is an
MVP test control only.

## 3. Confirm path

`confirm_booking()` in `app/services/booking_service.py`:

1. Replay an already recorded idempotency key and return the original booking.
2. Validate hold ownership, expiry, lock ownership and seat state.
3. Reuse or create one booking row per hold (`hold_id` is unique).
4. Create a payment attempt, then apply the mock scenario.
5. On `SUCCEEDED`, lock the booking row, finalise in one transaction, release
   locks and publish events.
6. On `FAILED` or `PENDING`, return HTTP 402 or 202 without confirming.

## 4. Webhook path

`POST /api/v1/webhooks/payments` verifies HMAC-SHA256 over the raw body with
`TICKETFLOW_WEBHOOK_SECRET`:

```python
provided = signature.removeprefix("sha256=").strip()
expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
return hmac.compare_digest(expected, provided)
```

A bad signature returns 401. `WebhookPayload` is parsed with
`model_validate_json`; an invalid body returns 422 with
`INVALID_WEBHOOK_PAYLOAD`.

`handle_payment_webhook()` then:

1. Returns the recorded result for a duplicate `event_id`.
2. Re-checks hold status, expiry, lock ownership and confirmed seats.
3. On success with all checks passing, finalises the booking and records the
   event in the same transaction.
4. On a late success after expiry or lost locks, refunds the mock payment, sets
   the booking to `EXPIRED` (or `PAYMENT_FAILED` for a seat conflict) and
   records the reason.
5. On Redis failure during verification, records the event for reconciliation
   and leaves the booking `PENDING_PAYMENT` — never confirms blind.

## 5. Idempotency behaviour

- `Idempotency-Key` on `POST /payments` returns the original payment on replay.
- `Idempotency-Key` on confirm returns the original booking.
- Webhooks deduplicate on `event_id` via the partial unique index on
  `idempotency_records.provider_event_id`.
- Duplicate confirm after success refunds the duplicate attempt
  (`duplicate_confirm_after_success`).

### Verified limits

- `request_hash()` exists in `app/services/payment_service.py` and a
  `request_hash` column exists in the schema, but neither is used. A key is not
  bound to a request payload. Audit probe: sending the same key with
  `payment_scenario=success` then `failure` returned the same booking twice,
  silently ignoring the changed payload.
- `get_payment_by_key()` looks up `payments.idempotency_key` globally. Audit
  probe: user A and user B sending the same key to `POST /payments` both
  received user A's payment row, including its amount. Keys must be scoped per
  user before any real deployment.
- Concurrent delivery of 20 confirms at the expiry boundary produced one
  confirmed booking, 14 conflicts, 5 expiries, two refunds and zero database
  conflicts.

## 6. Reconciliation gap

The `reconciliation_required_redis_unavailable` webhook path records an event
but has no scheduled reconciliation worker. A payment left in that state needs
manual intervention. This is documented, not implemented as automation.

## 7. Tests

`tests/integration/test_api_flow.py` covers decline and retry, timeout then
webhook success, duplicate webhook, bad signature, webhook failure, payment
idempotency and cancel/refund. `tests/concurrency/test_concurrency.py` covers
concurrent confirm, duplicate concurrent webhooks and late success after
expiry. All passed on 19 Dec 2026.
