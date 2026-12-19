# Changelog

Format follows Keep a Changelog. Dates are the dates of the audited commits and
the audit, not release dates. There is no tagged release.

## [Unreleased]

### Added

- Independent source-code and runtime audit documentation (19 Dec 2026).
- Documentation for concurrency control, Redis design, WebSocket events,
  payment workflow, failure recovery, security, deployment and load testing.
- Root `CONTRIBUTING.md`, `SECURITY.md` and this changelog.

## [0.1.0] — 2026-12-14

### Added

- FastAPI application factory, health and readiness endpoints, error envelope
  and request-ID middleware.
- SQLAlchemy async models and Alembic initial migration for catalog, holds,
  bookings, booking seats, payments and idempotency records.
- Redis Lua seat locks with 480-second TTL and owner-token checks.
- Seat availability, hold, confirm, cancel and payment HTTP endpoints.
- Mock payment scenarios, HMAC-signed webhooks and webhook deduplication.
- WebSocket seat snapshots and live events, plus a Redis sorted-set waiting
  room.
- Hold-expiry sweeper and lazy expiry on read.
- 37 automated tests, Locust load harness and engineering documentation.

### Fixed

- Waiting-room rank instability under a backwards clock step (monotonic
  join scores and regression test).
- Production image missing the `greenlet` dependency required by SQLAlchemy
  asyncio.

### Known issues at 0.1.0 (found in audit, not fixed)

- `POST /payments` idempotency keys are global rather than per user; two users
  can receive the same payment row.
- `IdempotencyRecord.request_hash` is never written or verified.
- A Redis TTL expiry can leave a stale ACTIVE database hold row while a second
  user acquires the same seat.
