# API contracts

Base path: `/api/v1`. Interactive OpenAPI: `GET /docs` on the running app.

All errors use one envelope:

```json
{"error": {"code": "SEAT_UNAVAILABLE", "message": "..."}, "request_id": "..."}
```

Every response carries an `X-Request-ID` header. Clients may send their own
`X-Request-ID`; the server uses it when present.

## Identity (MVP only)

The header `X-User-Id` identifies the caller. The default is `demo-user`.
This is a local stand-in for real auth. Replace it with verified JWT or
session claims before any real use. Never trust this header from untrusted
clients without an authenticating gateway.

## Endpoints

| Method | Path | Success | Notes |
|---|---|---|---|
| GET | `/health` | 200 | Process is up. |
| GET | `/ready` | 200 / 503 | Checks PostgreSQL and Redis. |
| GET | `/api/v1/movies` | 200 | `limit`, `offset` query params. |
| GET | `/api/v1/movies/{id}` | 200 / 404 | |
| GET | `/api/v1/shows` | 200 | Optional `movie_id` filter. |
| GET | `/api/v1/shows/{id}` | 200 / 404 | |
| GET | `/api/v1/shows/{id}/seats` | 200 / 503 | Status per seat: AVAILABLE, HELD, CONFIRMED. 503 if Redis is down. |
| POST | `/api/v1/holds` | 201 / 409 / 422 / 503 | Max 4 seats. 409 = seat taken. 503 = Redis down. |
| GET | `/api/v1/holds/{id}` | 200 / 403 / 404 | Owner only. `remaining_seconds` comes from Redis TTL. |
| DELETE | `/api/v1/holds/{id}` | 204 / 403 | Owner only. Safe token-checked release. |
| POST | `/api/v1/bookings/confirm` | 201 / 402 / 409 / 410 / 202 | See below. |
| GET | `/api/v1/bookings/{id}` | 200 / 403 / 404 | Owner only. |
| POST | `/api/v1/bookings/{id}/cancel` | 200 / 403 | Idempotent. Refunds mock payment. |
| POST | `/api/v1/payments` | 201 | Mock attempt. Optional `Idempotency-Key`. |
| POST | `/api/v1/webhooks/payments` | 200 / 401 | HMAC-SHA256 in `X-Webhook-Signature`. |
| POST | `/api/v1/waiting-room/join` | 200 | Body `{"show_id": "uuid"}`. |
| GET | `/api/v1/waiting-room/{show_id}/status` | 200 | Position, capacity, admitted flag. |
| DELETE | `/api/v1/waiting-room/{show_id}/leave` | 204 | |
| WS | `/ws/shows/{show_id}/seats` | — | Snapshot first, then live events. |

## Hold request

```json
{"show_id": "uuid", "seat_ids": ["A1", "A2"]}
```

Seat labels are case-insensitive. Duplicates are rejected. Response includes
`hold_id`, `expires_at`, and `remaining_seconds`.

## Confirm request

```json
{"hold_id": "uuid", "payment_scenario": "success"}
```

`payment_scenario` (`success` | `failure` | `timeout`) exists only to drive
the mock provider in local tests. Status codes:

| Code | Meaning |
|---|---|
| 201 | Booking CONFIRMED. |
| 402 `PAYMENT_FAILED` | Mock decline. Hold stays ACTIVE for retry. |
| 202 `PAYMENT_PENDING` | Mock timeout. Wait for webhook. Hold stays ACTIVE. |
| 409 `SEAT_CONFLICT` | Seats lost after payment. Mock payment refunded. |
| 409 `HOLD_NOT_OWNED` | Locks no longer belong to this hold. |
| 410 `HOLD_EXPIRED` | Hold TTL passed. Hold again if seat is free. |

Send `Idempotency-Key` on confirm and payment calls. A replay with the same
key returns the original result. No second charge is made.

## Webhook

Header `X-Webhook-Signature: <hex>` is HMAC-SHA256 of the raw body with
`TICKETFLOW_WEBHOOK_SECRET`. A `sha256=` prefix is accepted.

```json
{"event_id": "evt_123", "payment_id": "uuid", "status": "SUCCEEDED"}
```

`status` is `SUCCEEDED` or `FAILED`. `provider_ref` may replace
`payment_id`. Duplicate `event_id` values return `{"duplicate": true}` with
HTTP 200. Success alone never confirms a booking; the server re-checks hold
validity and lock ownership first.

## WebSocket events

```json
{"event": "seat.held", "show_id": "uuid", "seat_id": "A1", "expires_at": "..."}
{"event": "seat.snapshot", "show_id": "uuid", "seats": [...]}
```

Event types: `seat.held`, `seat.released`, `seat.confirmed`, `seat.expired`,
`seat.snapshot`. Send the text `ping` to receive `{"event": "pong"}`.
