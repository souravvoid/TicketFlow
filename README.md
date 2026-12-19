# TicketFlow

TicketFlow is a local-testing ticket-booking backend. It explores one question:
how do you prevent two users from booking the same seat when thousands of
requests arrive at once?

It is a two-day MVP. It is **not** a production booking platform. It runs as a
single FastAPI process with PostgreSQL and Redis. The committed code, tests and
load-test artifacts are described below exactly as verified in an independent
source-code and runtime audit (19 December 2026).

## 1. Problem statement

A popular show has a small, fixed inventory — for example 200 seats. Many users
try to reserve the same seat at the same time. A naive "check then insert"
flow lets two requests both observe a free seat and both confirm it. The result
is a double booking: two paying customers, one physical seat.

## 2. Why double booking is difficult

- Read-then-write checks are not atomic. Two transactions can read "free" before
  either writes.
- Money and inventory live in different systems here. A payment can succeed
  after a reservation has expired.
- Processes can crash between a Redis operation and a PostgreSQL commit. Redis
  and PostgreSQL do not share a transaction.
- Retries and duplicate provider webhooks can apply the same effect twice.

TicketFlow addresses these with two independent layers: an atomic Redis lock
for fast contention, and a PostgreSQL partial unique index as the final
authority. Neither layer alone is sufficient.

## 3. Key features (implemented)

- Hold seats for 480 seconds (8 minutes) with one atomic Redis Lua script.
- Confirm a booking in a single PostgreSQL transaction.
- Reject a second `CONFIRMED` row for the same `(show_id, seat_id)` with a
  partial unique index, even if application checks are bypassed.
- Mock payments with `success`, `failure` and `timeout` scenarios.
- HMAC-signed payment webhooks with event deduplication and compensation for
  late successes after expiry.
- WebSocket seat snapshots and live seat events.
- A Redis sorted-set waiting room with position polling.
- Idempotency keys for confirm and payment calls.
- A background hold-expiry sweeper and lazy expiry on read.
- 37 automated tests and a Locust load-test harness.

## 4. Technology stack

| Component | Version used in audit | Role |
|---|---|---|
| Python | 3.12 | Runtime |
| FastAPI | 0.168.0 | HTTP and WebSocket API |
| SQLAlchemy | 2.1.10 (async, asyncpg) | PostgreSQL access |
| Alembic | 1.20+ | Schema migrations |
| PostgreSQL | 16 | Durable bookings, payments, holds |
| Redis | 7 server, 8.2.1 client | Seat locks, waiting room, pub/sub |
| pytest / pytest-asyncio | 9.2 / 1.5 | Tests |
| HTTPX | 0.29 | ASGI test client |
| Locust | 2.48.0 | Load testing |
| Ruff | 0.17+ | Lint |
| Podman / Docker Compose | — | Local services |

## 5. System architecture

Solid arrows are implemented. Dashed arrows are **proposals only** — Kafka and
a message broker are not implemented in this repository.

```mermaid
flowchart LR
    Client["Client<br/>(HTTP / WebSocket)"] --> API["FastAPI app<br/>single Uvicorn worker"]
    API --> PG[("PostgreSQL 16<br/>bookings, payments,<br/>holds, catalog")]
    API --> R[("Redis 7<br/>seat locks, waiting room,<br/>pub/sub events")]
    API -.->|proposed, not built| Broker["Kafka / broker"]
    R -.->|proposed swap for pub/sub| Broker

    classDef implemented fill:#e8f5e9,stroke:#2e7d32,color:#1b5e20;
    classDef proposed fill:#fafafa,stroke:#9e9e9e,color:#757575,stroke-dasharray: 4 3;
    class Client,API,PG,R implemented;
    class Broker proposed;
```

The app is a modular monolith: `api` (thin routers) → `services` (logic) →
`models` (SQLAlchemy). See `docs/architecture.md`.

## 6. Booking lifecycle

```text
GET seats → POST /holds → POST /bookings/confirm → payment outcome
                                                      ├─ success → CONFIRMED
                                                      ├─ failure → retry in hold window
                                                      └─ timeout → webhook settles later
CONFIRMED → POST /bookings/{id}/cancel → CANCELLED (seat becomes resellable)
ACTIVE hold → expiry (lazy on touch or sweeper) → EXPIRED
```

Full state tables and crash-window analysis: `docs/booking-lifecycle.md`.

## 7. Concurrency-control strategy

1. `POST /holds` validates the show and seats in PostgreSQL, then runs one Lua
   script in Redis that sets every `seat_lock:{show_id}:{seat_label}` key with
   `NX EX 480` and a unique owner token. The script returns 0 if any key
   exists, so multi-seat acquisition is all-or-nothing.
2. A `seat_holds` row stores the labels, owner token and expiry in PostgreSQL.
3. `POST /bookings/confirm` re-verifies lock ownership in Redis and confirmed
   seat state in PostgreSQL, charges the mock provider, then finalises in one
   database transaction. A row lock serialises duplicate confirms of one hold.
4. The partial index rejects a second `CONFIRMED` seat row:

```sql
CREATE UNIQUE INDEX uq_confirmed_seat_per_show
  ON booking_seats (show_id, seat_id)
  WHERE state = 'CONFIRMED';
```

5. Locks are released only after the database commit, with an owner-token
   check inside Lua.

Detailed code references and limits: `docs/concurrency-control.md` and
`docs/redis-design.md`.

## 8. Redis atomic locking

Relevant excerpt from `app/core/redis.py` (`ACQUIRE_LUA`):

```lua
for i = 1, #KEYS do
  if redis.call('EXISTS', KEYS[i]) == 1 then return 0 end
end
for i = 1, #KEYS do
  redis.call('SET', KEYS[i], ARGV[1], 'NX', 'EX', ARGV[2])
end
return 1
```

`RELEASE_LUA` deletes a key only when `GET` matches the owner token.
`VERIFY_LUA` checks all keys against the token. Redis is configured with
`maxmemory-policy noeviction` so a lock key is never silently evicted; when
Redis is full, writes fail and the API returns 503.

## 9. PostgreSQL consistency guarantees

- `booking_seats` carries a denormalised `show_id` so the partial unique index
  can be expressed in SQL.
- `bookings.hold_id` is unique: one booking per hold.
- `UNIQUE(user_id, idempotency_key)` on bookings and a unique
  `payments.idempotency_key` provide dedupe storage.
- A partial unique index on `idempotency_records.provider_event_id` dedupes
  webhooks.
- Statuses are strings validated in Python, not database enums.

Schema details: `docs/database-design.md`.

## 10. Idempotency

- Confirm and payment endpoints accept `Idempotency-Key`.
- A replay returns the originally created resource instead of charging twice.
- Webhooks are deduplicated by `event_id`.
- **Known limits (verified):** `IdempotencyRecord.request_hash` exists in the
  schema but is never written or checked, so a key is not bound to a request
  payload. `POST /payments` looks up keys globally rather than per user; two
  users sending the same key receive the same payment row. See
  `docs/security.md` and `docs/payment-workflow.md`.

## 11. WebSocket and waiting room

- `GET /ws/shows/{show_id}/seats` sends a full snapshot, then `seat.held`,
  `seat.released`, `seat.confirmed` and `seat.expired` events.
- Events are published to Redis pub/sub and a local broadcaster; the manager
  deduplicates by `event_id`.
- The waiting room is a Redis sorted set scored by join time; entries older
  than the hold TTL are pruned on each call. The first `capacity` users are
  admitted. It is UI admission control only — it never grants seat rights.
- Verified in one process. The per-process score guard can behave differently
  with multiple workers. See `docs/websocket-events.md`.

## 12. Payment simulation and webhooks

Payments are a mock. `payment_scenario` is a client-supplied test control in
this MVP; a real system must never let the client decide the payment outcome.
Webhooks are verified with HMAC-SHA256 over the raw body
(`X-Webhook-Signature`, optional `sha256=` prefix) and compared with
`hmac.compare_digest`. See `docs/payment-workflow.md`.

## 13. Failure recovery

- Redis down → 503 on hold, seat read and waiting-room calls; no unsafe hold.
- Payment decline → booking `PAYMENT_FAILED`, hold stays active for retry.
- Timeout → payment stays `PENDING`, booking `PENDING_PAYMENT`; webhook settles
  it.
- Webhook success after expiry → mock payment refunded, booking `EXPIRED`.
- Crash after DB commit before lock release → locks expire by TTL; seat reads
  trust PostgreSQL first.
- **Consistency gap (verified):** after the Redis TTL expires but before the
  database hold is touched, a second user can acquire the seat while the first
  `seat_holds` row is still `ACTIVE`. Two ACTIVE rows can coexist. No double
  *booking* occurs because confirm checks lock ownership and the partial index,
  but the audit found this state directly. See `docs/failure-recovery.md`.

## 14. Repository structure

```text
app/
  main.py            app factory, middleware, error envelope, lifespan
  api/               routers and dependency providers
  core/              settings, database, Redis Lua locks, errors, seed
  models/            SQLAlchemy tables
  schemas/           Pydantic request/response models
  services/          seat, hold, booking, payment, event, waiting-room logic
  websocket/         connection manager and pub/sub subscriber
migrations/          Alembic initial schema
tests/               unit, integration, concurrency
loadtests/           Locust file and CSV output directory
docs/                architecture and engineering documentation
docs/adr/            architecture decision records
```

## 15. Prerequisites

- Python 3.12 and `uv`.
- Podman (with the user socket enabled) or Docker.
- About 2 GB free memory for PostgreSQL + Redis + one app process.

## 16. Installation

```bash
cp .env.example .env
# Replace every CHANGE_ME placeholder. Keep the password identical in
# POSTGRES_PASSWORD and in both database URLs.
uv sync
```

`uv sync` installs runtime and dev dependencies from `uv.lock`.

## 17. Environment configuration

Settings use the `TICKETFLOW_` prefix. See `.env.example` for the placeholder
list and `docs/deployment.md` for details. Change
`TICKETFLOW_WEBHOOK_SECRET` from its development placeholder before exposing
the app to anything beyond localhost.

## 18. Local setup

```bash
systemctl --user start podman.socket
export DOCKER_HOST=unix:///run/user/$(id -u)/podman/podman.sock
docker compose up -d postgres redis
uv run alembic upgrade head
```

Demo data (1 movie, 200 seats, 2 shows) is seeded on app start when
`TICKETFLOW_SEED_DEMO_DATA=true`.

## 19. Running the application

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/ready
```

Interactive OpenAPI: <http://127.0.0.1:8000/docs>.

## 20. API usage example

```bash
SHOW_ID=$(curl -s http://127.0.0.1:8000/api/v1/shows \
  | python3 -c "import json,sys; print(json.load(sys.stdin)[0]['id'])")

HOLD=$(curl -s -X POST http://127.0.0.1:8000/api/v1/holds \
  -H 'X-User-Id: user-1' -H 'Content-Type: application/json' \
  -d "{\"show_id\":\"$SHOW_ID\",\"seat_ids\":[\"A1\"]}")

HOLD_ID=$(echo "$HOLD" | python3 -c "import json,sys; print(json.load(sys.stdin)['hold_id'])")

curl -s -X POST http://127.0.0.1:8000/api/v1/bookings/confirm \
  -H 'X-User-Id: user-1' -H 'Idempotency-Key: demo-1' \
  -H 'Content-Type: application/json' -d "{\"hold_id\":\"$HOLD_ID\"}"
```

Full endpoint reference: `docs/api-contracts.md`.

## 21. Automated tests

```bash
uv run pytest tests/unit
uv run pytest tests/integration
uv run pytest tests/concurrency
uv run pytest
uv run ruff check app tests
```

Integration and concurrency tests truncate their target database and flush
Redis DB 1. Point `TEST_DATABASE_URL` at a dedicated database so the demo
database is not affected.

## 22. Load tests

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 &
uv run locust -f loadtests/locustfile.py --headless -u 50 -r 10 -t 20s \
  --csv loadtests/results/run50 --host http://127.0.0.1:8000
```

Run one phase at a time. See `docs/load-testing.md`.

## 23. Actual test results (audit run, 19 Dec 2026)

| Suite | Command | Exit | Result |
|---|---|---:|---|
| Unit | `uv run pytest tests/unit` | 0 | 11 passed |
| Integration | `uv run pytest tests/integration` | 0 | 14 passed |
| Concurrency | `uv run pytest tests/concurrency` | 0 | 12 passed |
| Full | `uv run pytest` | 0 | 37 passed in 8.72 s |
| Lint | `uv run ruff check app tests` | 0 | All checks passed |

Environment: PostgreSQL `ticketflow_test`, Redis DB 1, all services healthy.
No tests were skipped and no test was modified.

## 24. Actual load-test evidence

From the committed Locust CSVs (`loadtests/results/`, note: `*.csv` is
git-ignored, so these files are local evidence, not committed artifacts):

| Users | Requests | Failures | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
|---:|---:|---:|---:|---:|---:|---:|
| 50 | 587 | 0 | 29.8 | 1200 | 2800 | 4100 |
| 100 | 696 | 0 | 35.9 | 1700 | 5900 | 9300 |
| 200 | 730 | 0 | 37.3 | 2900 | 10000 | 14000 |
| 500 | 814 | 0 | 41.7 | 3200 | 15000 | 17000 |

The report claims zero confirmed-seat conflicts after each phase, checked by
manual SQL. No script in the repository reproduces that check from the CSVs.

## 25. Known limitations

1. Identity is the `X-User-Id` header. There is no authentication.
2. `payment_scenario` is controlled by the client.
3. One Uvicorn worker. Throughput and latency do not scale to large audiences.
4. No CORS, no rate limiting, no WAF.
5. Waiting-room admission does not throttle the hold endpoint.
6. Redis data loss mid-hold leaves holds unconfirmable (fail closed).
7. Seat reads and holds are the latency bottleneck under load.
8. Cross-user payment idempotency-key collision (see above).
9. Idempotency keys are not bound to request payloads.
10. Kafka is not implemented; Redis pub/sub is used instead.

## 26. Production-readiness gaps

Real authn/authz, CORS policy, rate limits, multiple workers with a shared
seat-map cache, a real payment provider with key rotation, reconciliation for
stuck payments, TLS, metrics/alerts, backups, a separate load-test host and a
production-like load test are all missing. See `docs/security.md`.

## 27. Future improvements

Ordered by evidence, not ambition: scope payment idempotency keys per user;
write and verify `request_hash`; reconcile stale ACTIVE holds with Redis TTL;
shorten the database session scope in seat reads; cache the seat map; then
consider multiple workers and a broker replacement for pub/sub.

## 28. Contributing

See `CONTRIBUTING.md` for setup, test conventions and change scope.

## 29. License

No license file has been selected. The code is provided as-is for inspection
and local study; it should not be described as open source under a specific
license until the owner chooses one. See `SECURITY.md` for reporting contact
guidance.
