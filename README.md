# TicketFlow

TicketFlow is a high-concurrency ticket booking backend. It is a
two-day MVP for local testing. It is not a production system.

Main problem: prevent double bookings. Many users try to reserve the
same seat at the same time. One user gets a seat for 8 minutes. Payment
can succeed, fail, time out, or arrive twice by webhook.

Correctness result: exactly one owner per seat. PostgreSQL enforces this
rule. Redis gives atomic holds. Load tests show 0 double bookings.

Note on language: this document uses short sentences and active voice
(ASD-STE100-oriented). It does not claim formal ASD-STE100 compliance.

## Architecture

See `docs/architecture.md` for the full diagram. Summary:

```text
Client --HTTP/WS--> FastAPI (1 process)
                      |          |
                 PostgreSQL    Redis (locks, pub/sub)
```

- PostgreSQL stores bookings, payments, holds. A partial unique index
  allows one CONFIRMED seat per show and seat (see ADR 003).
- Redis stores seat locks with a 480-second TTL. Lua scripts make
  multi-seat acquisition atomic (see ADR 002).
- `EventService` publishes seat events. Redis Pub/Sub carries events
  between processes. The publisher can be replaced by Kafka later.
- ADRs: `docs/adr/001` (monolith), `002` (Redis holds), `003` (DB integrity).

## Technology stack

Python 3.12, FastAPI, uv, PostgreSQL 16, SQLAlchemy 2.x (async),
Alembic, Redis 7, Pydantic v2, pytest, HTTPX, Locust, WebSockets.
One Uvicorn worker. PostgreSQL and Redis run in containers only.

## Prerequisites

1. Fedora Linux (or similar). 8 GB RAM is enough.
2. `uv` and Docker (or Podman with the Docker socket, see below).
3. No global pip. Always use `uv run`.

## Installation

1. Clone or open this directory.
2. Copy the environment file: `cp .env.example .env`
3. Install dependencies: `uv sync`
4. Start the services: `docker compose up -d postgres redis`

If the Docker daemon is not running, start it, or use Podman:

```bash
systemctl --user start podman.socket
export DOCKER_HOST=unix:///run/user/$(id -u)/podman/podman.sock
docker compose up -d postgres redis
```

## Environment configuration

Settings use the prefix `TICKETFLOW_`. File: `.env` (never commit it).

| Variable | Default | Meaning |
|---|---|---|
| `TICKETFLOW_DATABASE_URL` | `postgresql+asyncpg://...@localhost:5433/ticketflow` | PostgreSQL DSN |
| `TICKETFLOW_REDIS_URL` | `redis://localhost:6380/0` | Redis DSN |
| `TICKETFLOW_HOLD_TTL_SECONDS` | `480` | Hold lifetime (8 minutes) |
| `TICKETFLOW_MAX_SEATS_PER_USER` | `4` | Max seats per hold |
| `TICKETFLOW_WEBHOOK_SECRET` | dev placeholder | HMAC key for webhooks. Change it. |
| `TICKETFLOW_SEED_DEMO_DATA` | `true` | Seed demo movie and 200 seats on start |
| `TICKETFLOW_HOLD_SWEEPER_INTERVAL_SECONDS` | `15` | Hold expiry sweeper (`0` = off) |
| `TICKETFLOW_WAITING_ROOM_CAPACITY` | `100` | Admitted waiting-room users |
| `TEST_DATABASE_URL` / `TEST_REDIS_URL` | compose defaults | Test overrides |

PostgreSQL host port is 5433. Redis host port is 6380. Change them with
`POSTGRES_PORT` / `REDIS_PORT` in `.env` if the ports are busy.

Resource limits are set in `docker-compose.yml`: PostgreSQL uses
`shared_buffers=128MB` and `max_connections=25`. Redis uses 128 MB with
policy `noeviction`, so Redis never evicts a seat lock.

## Database setup

1. Start PostgreSQL and Redis (above).
2. Apply migrations: `uv run alembic upgrade head`
3. Seed data happens on app start when `SEED_DEMO_DATA=true`:
   1 movie, 1 theatre, 1 screen, 200 seats (A1–J20), 2 shows.

## Run the app

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

API documentation: <http://127.0.0.1:8000/docs> (OpenAPI).

Quick check:

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/ready
curl http://127.0.0.1:8000/api/v1/shows
```

Full flow:

```bash
SHOW_ID=$(curl -s http://127.0.0.1:8000/api/v1/shows | python3 -c "import json,sys; print(json.load(sys.stdin)[0]['id'])")
curl -s -X POST http://127.0.0.1:8000/api/v1/holds \
  -H 'X-User-Id: user-1' -H 'Content-Type: application/json' \
  -d "{\"show_id\": \"$SHOW_ID\", \"seat_ids\": [\"A1\", \"A2\"]}"
# Use the returned hold_id:
curl -s -X POST http://127.0.0.1:8000/api/v1/bookings/confirm \
  -H 'X-User-Id: user-1' -H 'Idempotency-Key: demo-1' \
  -H 'Content-Type: application/json' -d '{"hold_id": "<HOLD_ID>"}'
```

WebSocket seat updates: `ws://127.0.0.1:8000/ws/shows/{show_id}/seats`.
The first message is a snapshot. Then come `seat.held`, `seat.released`,
`seat.confirmed`, and `seat.expired` events. See
`docs/api-contracts.md`.

Docker app option (profile `app`, not needed for development):

```bash
docker compose --profile app up -d app
```

## API summary

| Area | Endpoints |
|---|---|
| System | `GET /health`, `GET /ready` |
| Catalogue | `GET /api/v1/movies`, `GET /api/v1/movies/{id}`, `GET /api/v1/shows`, `GET /api/v1/shows/{id}` |
| Seats | `GET /api/v1/shows/{id}/seats` |
| Holds | `POST/GET/DELETE /api/v1/holds[/{id}]` |
| Bookings | `POST /api/v1/bookings/confirm`, `GET /api/v1/bookings/{id}`, `POST /api/v1/bookings/{id}/cancel` |
| Payments | `POST /api/v1/payments`, `POST /api/v1/webhooks/payments` |
| Waiting room | `POST /api/v1/waiting-room/join`, `GET /api/v1/waiting-room/{id}/status`, `DELETE /api/v1/waiting-room/{id}/leave` |

Details, status codes, and examples: `docs/api-contracts.md`.

## Testing

Start PostgreSQL and Redis first. Then run tests in order (cheap first,
sequential, one process):

```bash
uv run pytest tests/unit
uv run pytest tests/integration
uv run pytest tests/concurrency
uv run pytest
uv run ruff check app tests
```

Expected: 37 tests pass. Concurrency tests cover 20 users racing for one
seat, all-or-nothing multi-seat holds, expiry before payment, concurrent
confirm, duplicate webhooks, Redis outage, and the database uniqueness
guard. See `docs/testing-strategy.md` and `docs/failure-scenarios.md`.

## Load testing

Run one phase at a time. Keep available memory above 1.5 GB.

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 &
uv run locust -f loadtests/locustfile.py --headless -u 50 -r 10 -t 20s \
  --csv loadtests/results/run50 --host http://127.0.0.1:8000
```

Ramp used for the delivered report: 50, 100, 200, 500 users. The 2,000-user
target was not attempted: latency at 500 users was already high on this
machine. Results: `docs/performance-report.md`. Headline numbers:
0 failures, 0 double bookings, ≈30–42 requests/second (single process,
shared host). Latency is the known weakness; see the report.

## Documentation

| File | Content |
|---|---|
| `docs/architecture.md` | System design and failure summary |
| `docs/api-contracts.md` | Endpoint contracts and status codes |
| `docs/database-design.md` | Schema and the partial unique index |
| `docs/booking-lifecycle.md` | Hold → payment → confirm state machine |
| `docs/failure-scenarios.md` | 20 failure cases and their tests |
| `docs/testing-strategy.md` | Test layers and commands |
| `docs/performance-report.md` | Real Locust measurements |
| `docs/adr/` | Architecture decision records 001–003 |

## Known limitations

1. Identity is the `X-User-Id` header. It is a local stand-in only.
   Add real auth (JWT/session) before any real use. Do not expose
   PostgreSQL or Redis on a public network.
2. Payments are a mock. No real money moves. Webhook HMAC uses one
   shared secret; a real provider needs key rotation and replay checks.
3. One process. Throughput and latency do not scale to 100,000 users.
   The design is safe for many processes, but this MVP runs one.
4. The waiting room is basic: a sorted set with a capacity flag.
   It does not throttle the hold endpoint.
5. No admin UI, no refunds workflow beyond mock compensation, no
   price/seat-layout editing, no email or SMS.
6. Redis data loss mid-hold makes holds unconfirmable (fail closed).
   Recover by holding seats again. Persistence is AOF with noeviction.
7. Seat reads and holds are the latency bottleneck under load
   (see performance report). Cache the seat map before scaling.

## Before production (summary)

Real authn/authz, WAF/rate limits, separate Locust host, multiple app
workers, seat-map caching, payment provider integration with key
rotation, reconciliation job for stuck payments, metrics/alerts,
backups, and a load test on production-like hardware. Details in
`docs/performance-report.md`.
