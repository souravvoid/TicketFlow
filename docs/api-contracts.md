# API reference

Base path: `/api/v1`. Interactive OpenAPI: `GET /docs` on the running app.
All error responses use one envelope:

```json
{"error": {"code": "SEAT_UNAVAILABLE", "message": "..."}, "request_id": "..."}
```

Every response carries `X-Request-ID`. Clients may send their own header and
the server reuses it. Request validation errors use code `VALIDATION_ERROR`
with an `error.details` array.

## 1. Identity

`X-User-Id` identifies the caller; the default is `demo-user`. This is a
local stand-in for authentication, not a security control. See
`docs/security.md`.

## 2. Endpoint index

| Method | Path | Success | Other statuses |
|---|---|---|---|
| GET | `/health` | 200 | — |
| GET | `/ready` | 200 | 503 |
| GET | `/api/v1/movies` | 200 | 422 |
| GET | `/api/v1/movies/{id}` | 200 | 404, 422 |
| GET | `/api/v1/shows` | 200 | 422 |
| GET | `/api/v1/shows/{id}` | 200 | 404, 422 |
| GET | `/api/v1/shows/{id}/seats` | 200 | 404, 422, 503 |
| POST | `/api/v1/holds` | 201 | 409, 422, 503 |
| GET | `/api/v1/holds/{id}` | 200 | 403, 404, 422 |
| DELETE | `/api/v1/holds/{id}` | 204 | 403, 404, 422 |
| POST | `/api/v1/bookings/confirm` | 201 | 202, 402, 403, 404, 409, 410, 422 |
| GET | `/api/v1/bookings/{id}` | 200 | 403, 404, 422 |
| POST | `/api/v1/bookings/{id}/cancel` | 200 | 403, 404, 409 |
| POST | `/api/v1/payments` | 201 | 400 |
| POST | `/api/v1/webhooks/payments` | 200 | 401, 404, 422 |
| POST | `/api/v1/waiting-room/join` | 200 | 404, 422, 503 |
| GET | `/api/v1/waiting-room/{show_id}/status` | 200 | 404, 422, 503 |
| DELETE | `/api/v1/waiting-room/{show_id}/leave` | 204 | 422, 503 |
| WS | `/ws/shows/{show_id}/seats` | — | close 4400 / 4404 |

## 3. System

### `GET /health`

No dependencies checked.

```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok","version":"0.1.0"}
```

### `GET /ready`

Executes `SELECT 1` in PostgreSQL and `PING` in Redis. Returns HTTP 503
when either fails.

```bash
curl -s http://127.0.0.1:8000/ready
# {"status":"ready","database":"ok","redis":"ok"}
```

## 4. Catalogue

`GET /api/v1/movies?limit=50&offset=0` — `limit` 1-200, `offset` >= 0.

`GET /api/v1/movies/{id}` — UUID path parameter.

`GET /api/v1/shows?movie_id=<uuid>&limit=50&offset=0` — optional movie filter.

`GET /api/v1/shows/{id}` — UUID path parameter.

```bash
curl -s http://127.0.0.1:8000/api/v1/shows | python3 -m json.tool
```

## 5. Seats

### `GET /api/v1/shows/{show_id}/seats`

Response: `{"show_id": "uuid", "seats": [SeatOut]}`. Seat status is one of
`AVAILABLE`, `HELD`, `CONFIRMED`. `expires_at` for a held seat is derived from
the Redis TTL. Returns 503 if Redis is unavailable.

```bash
curl -s http://127.0.0.1:8000/api/v1/shows/<show-id>/seats
```

## 6. Holds

### `POST /api/v1/holds`

Headers: `X-User-Id`. Body:

```json
{"show_id": "uuid", "seat_ids": ["A1", "A2"]}
```

Validation: 1-4 labels, each matching `^[A-Z]{1,2}\d{1,3}$`, duplicates
rejected, labels must belong to the show. Response `201` `HoldOut`:

```json
{"hold_id":"uuid","show_id":"uuid","user_id":"user-1","seat_ids":["A1"],
 "status":"ACTIVE","expires_at":"...","remaining_seconds":480}
```

`409 SEAT_UNAVAILABLE` means a lock or confirmed seat exists.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/holds \
  -H 'X-User-Id: user-1' -H 'Content-Type: application/json' \
  -d '{"show_id":"<show-id>","seat_ids":["A1"]}'
```

### `GET /api/v1/holds/{hold_id}`

Owner only. Returns `remaining_seconds` from the Redis TTL. `403` for a
non-owner, `404` if missing.

### `DELETE /api/v1/holds/{hold_id}`

Owner only. Token-checked Lua release. `204` on success; repeat calls are
effectively no-ops for non-ACTIVE holds.

## 7. Bookings

### `POST /api/v1/bookings/confirm`

Headers: `X-User-Id`, optional `Idempotency-Key`. Body:

```json
{"hold_id": "uuid", "payment_scenario": "success"}
```

`payment_scenario` is `success`, `failure` or `timeout` and exists only to
drive the mock provider. Status codes:

| Code | Code name | Meaning |
|---|---|---|
| 201 | — | Booking CONFIRMED |
| 202 | `PAYMENT_PENDING` | Timeout; await webhook, hold remains active |
| 402 | `PAYMENT_FAILED` | Mock decline; hold remains active for retry |
| 409 | `SEAT_CONFLICT` | Seats lost after payment; mock payment refunded |
| 409 | `HOLD_NOT_OWNED` | Locks no longer belong to this hold |
| 410 | `HOLD_EXPIRED` | Hold TTL passed |

Replaying the same `Idempotency-Key` returns the original booking. The key is
not bound to the request payload (`request_hash` is unused) — see
`docs/payment-workflow.md`.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/bookings/confirm \
  -H 'X-User-Id: user-1' -H 'Idempotency-Key: demo-1' \
  -H 'Content-Type: application/json' -d '{"hold_id":"<hold-id>"}'
```

### `GET /api/v1/bookings/{booking_id}`

Owner only; returns `BookingOut` with nested seat rows.

### `POST /api/v1/bookings/{booking_id}/cancel`

Owner only. `CONFIRMED -> CANCELLED`: seat rows flip to `CANCELLED` (freeing the
partial-index slot), succeeded payments become `REFUNDED`, and `seat.released`
is published. Repeated calls return the same booking.

## 8. Payments

### `POST /api/v1/payments`

Headers: `X-User-Id`, optional `Idempotency-Key`. Body fields: `booking_id`,
`hold_id`, `amount_cents` (> 0), `currency`, `payment_scenario`. At least one
of `booking_id`, `hold_id` or `amount_cents` is required. Returns `201`
`PaymentOut`.

Important: idempotency keys on this endpoint are global, not per user. Two
users sending the same key receive the same payment row. Do not rely on this
endpoint for multi-tenant key isolation.

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/payments \
  -H 'X-User-Id: user-1' -H 'Content-Type: application/json' \
  -d '{"amount_cents":1000}'
```

### `POST /api/v1/webhooks/payments`

Header: `X-Webhook-Signature: <hex>` — HMAC-SHA256 of the raw body with
`TICKETFLOW_WEBHOOK_SECRET`. A `sha256=` prefix is accepted. Invalid signatures
return 401. Body:

```json
{"event_id":"evt_123","payment_id":"uuid","status":"SUCCEEDED"}
```

`status` is `SUCCEEDED` or `FAILED`; `provider_ref` may replace `payment_id`.
Duplicate `event_id` returns `{"duplicate":true}` with HTTP 200. Success alone
never confirms a booking; hold validity and lock ownership are re-checked.
See `docs/payment-workflow.md`.

```bash
BODY='{"event_id":"evt-1","payment_id":"<payment-id>","status":"SUCCEEDED"}'
SIG=$(printf %s "$BODY" | openssl dgst -sha256 -hmac 'test-webhook-secret' -hex | awk '{print $2}')
curl -s -X POST http://127.0.0.1:8000/api/v1/webhooks/payments \
  -H "X-Webhook-Signature: $SIG" -H 'Content-Type: application/json' -d "$BODY"
```

## 9. Waiting room

- `POST /api/v1/waiting-room/join` — body `{"show_id":"uuid"}`, returns
  position, total waiting, capacity and admitted flag.
- `GET /api/v1/waiting-room/{show_id}/status` — same response shape.
- `DELETE /api/v1/waiting-room/{show_id}/leave` — `204`.

Entries older than the hold TTL are pruned on each call. Admission does not
grant seat rights and does not throttle `POST /holds`.

## 10. WebSocket events

`ws://127.0.0.1:8000/ws/shows/{show_id}/seats` sends a `seat.snapshot` first,
then `seat.held`, `seat.released`, `seat.confirmed` and `seat.expired`. Send
`ping` to receive `pong`. See `docs/websocket-events.md`.

## 11. OpenAPI verification

Endpoint paths, methods, status codes and schema field names in this document
were checked against `app/api/*.py`, `app/schemas/*.py` and the running app's
OpenAPI route table on 19 December 2026.
