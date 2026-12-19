# Security assessment

Scope: local-testing MVP on 19 December 2026. This document records what the
code actually does. It is not a certification.

## 1. Authentication

There is none. `get_current_user_id()` in `app/api/deps.py` reads the
`X-User-Id` header and falls back to `demo-user`. Any caller can claim any
identity. This is a deliberate local stand-in, documented in the function and
in `docs/api-contracts.md`. It must be replaced with verified JWT or session
claims before any real use.

## 2. Authorization

Ownership checks exist on hold read/delete and booking read/cancel: the
`user_id` from the header is compared with the resource owner, returning 403 on
mismatch. These checks are only as strong as the identity header. Webhook
endpoints have no user identity and are protected by an HMAC signature.

## 3. CORS

No `CORSMiddleware` is registered in `app/main.py`. Browser clients on other
origins are blocked by default. This is a functional gap for a web frontend,
not a security control that is currently protecting data — the API itself is
unauthenticated.

## 4. Rate limiting

Not implemented. There is no rate limit on holds, confirm, payments or
waiting-room joins. Under abuse, the Redis and PostgreSQL pools can be
exhausted. The waiting room does not throttle `POST /holds`.

## 5. Input validation

- Pydantic v2 models validate bodies: UUID fields, `Literal` payment scenarios,
  seat label regex `^[A-Z]{1,2}\d{1,3}$`, duplicate rejection, `min_length=1`,
  `max_length=4`, and monetary fields constrained `gt=0`.
- Query parameters use `Query(ge=..., le=...)` for pagination.
- FastAPI's `RequestValidationError` handler returns a consistent envelope.
- Seat labels are normalised (uppercase, stripped) before use.

## 6. SQL injection

Application queries use SQLAlchemy ORM constructs with bound parameters. The
only raw SQL in application code is `text("SELECT 1")` in the readiness probe.
Raw `TRUNCATE` statements exist only in test fixtures against a dedicated test
database. No user input is concatenated into SQL.

## 7. Secrets management

- `TICKETFLOW_WEBHOOK_SECRET` defaults in code and `.env.example` to
  `change-me-local-dev-secret`. Change it before exposing the app.
- `.env` is git-ignored and was not committed.
- `.env.example` contains placeholders only.
- No API keys, tokens or private URLs are committed.
- A webhook secret is a single shared value; there is no key rotation.

## 8. Webhook signature verification

HMAC-SHA256 over the raw request body, compared with `hmac.compare_digest`.
The `sha256=` prefix is accepted. There is no timestamp or nonce check; replay
protection relies on `event_id` deduplication. Event IDs have no format
constraint beyond 1-255 characters.

## 9. Payment security

Payments are mock. The client supplies `payment_scenario`, so a client can
choose `success`. A real integration must obtain the outcome from the provider
webhook only, with server-side verification and reconciliation.

## 10. Redis and PostgreSQL access control

The compose file publishes Redis on host port 6380 and PostgreSQL on host port
5433 with a development password and no TLS. Neither is protected by a
firewall rule in the repository. Bind to localhost or a private network before
use beyond a local machine. Redis has no `requirepass`.

## 11. Logging and observability

- Correlation middleware assigns `X-Request-ID` (or accepts a client value),
  sets the response header and logs method, path, status and duration.
- Unhandled exceptions are logged with a traceback; clients receive a generic
  500 envelope.
- There are no metrics, traces, alerts or structured audit log for state
  changes.

## 12. Multiple workers

Correctness primitives (Redis Lua locks, partial unique index, Redis pub/sub)
work across workers. The following are process-local: the WebSocket
connection manager and event dedupe set, the waiting-room monotonic score
guard, and the app state holding clients and services. The seed step in
lifespan is also per process and relies on a database pre-check. No
multi-worker deployment has been tested here.

## 13. Verified defects with security impact

1. **Cross-user payment idempotency collision.** `get_payment_by_key()` is
   global. Two users sending the same `Idempotency-Key` to `POST /payments`
   receive the same payment row (same ID and amount), confirmed by audit probe.
2. **Idempotency key not bound to payload.** `request_hash` is never written or
   verified; a replay with a different payload returns the original result.
3. **Unauthenticated identity header.** Any client can act as any user.

## 14. Production blockers summary

Real authn/authz, CORS policy, rate limiting, TLS, secrets rotation, a real
payment provider, reconciliation automation, metrics/alerts, backups, and a
production-like load test are all absent. A healthy `/ready` endpoint does not
change this assessment.
