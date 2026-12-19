# Deployment and local operations

TicketFlow is intended for local testing. The instructions below reproduce the
environment used in the 19 December 2026 audit.

## 1. Required software

- Python 3.12 (see `.python-version`).
- `uv` for dependency and environment management.
- Podman with the user socket, or Docker with a running daemon.
- Approximately 2 GB free memory for the two services and one app process.

## 2. services

`docker-compose.yml` defines PostgreSQL 16 and Redis 7 with named volumes.
A third `app` service exists under the `app` profile and builds `Dockerfile`.

```bash
systemctl --user start podman.socket
export DOCKER_HOST=unix:///run/user/$(id -u)/podman/podman.sock
docker compose up -d postgres redis
docker compose ps
```

Host ports default to 5433 (PostgreSQL) and 6380 (Redis). They are configurable
through `POSTGRES_PORT` and `REDIS_PORT`.

Resource limits: PostgreSQL `shared_buffers=128MB`, `max_connections=25`,
`mem_limit=512m`; Redis `maxmemory=128mb`, `noeviction`, `mem_limit=256m`.

## 3. Environment

Copy `.env.example` to `.env` and replace every `CHANGE_ME` placeholder. Keep
the database user, password and database name consistent across
`POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` and both database URLs.
Change `TICKETFLOW_WEBHOOK_SECRET`. Never commit `.env`.

Application settings use the `TICKETFLOW_` prefix and are loaded from `.env`:

| Variable | Default | Meaning |
|---|---|---|
| `TICKETFLOW_DATABASE_URL` | compose DSN | Async PostgreSQL DSN |
| `TICKETFLOW_REDIS_URL` | `redis://localhost:6380/0` | Redis DSN |
| `TICKETFLOW_HOLD_TTL_SECONDS` | 480 | Reservation lifetime |
| `TICKETFLOW_MAX_SEATS_PER_USER` | 4 | Maximum seats per hold |
| `TICKETFLOW_WEBHOOK_SECRET` | placeholder | HMAC key for webhooks |
| `TICKETFLOW_SEED_DEMO_DATA` | true | Seed demo catalogue on start |
| `TICKETFLOW_LOG_LEVEL` | INFO | Root log level |
| `TICKETFLOW_HOLD_SWEEPER_INTERVAL_SECONDS` | 15 | 0 disables sweeper |
| `TICKETFLOW_WAITING_ROOM_CAPACITY` | 100 | Admitted users |
| `TICKETFLOW_REDIS_SOCKET_CONNECT_TIMEOUT` | 2 | Redis connect timeout |
| `TICKETFLOW_REDIS_SOCKET_TIMEOUT` | 3 | Redis socket timeout |

## 4. Migrations

```bash
uv run alembic upgrade head
```

There is one revision, `1824be3e03e3_initial_schema.py`. `Base.metadata.create_all`
is used by tests and by the demo seed path, not as a substitute for migrations
in a deployed database.

## 5. Running the app

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Or via the compose profile:

```bash
docker compose --profile app up -d app
```

The Dockerfile installs dependencies from the frozen lockfile with
`--no-dev`, and copies `app/`, `migrations/` and `alembic.ini`. A `greenlet`
dependency is present because SQLAlchemy asyncio requires it.

## 6. Health checks

- `GET /health` — process liveness, no dependency checks.
- `GET /ready` — executes `SELECT 1` in PostgreSQL and `PING` in Redis;
  returns 503 when either fails.

## 7. Tests without touching demo data

```bash
podman exec ticketflow-postgres createdb -U ticketflow ticketflow_test
export TEST_DATABASE_URL=postgresql+asyncpg://ticketflow:<password>@localhost:5433/ticketflow_test
export TEST_REDIS_URL=redis://localhost:6380/1
uv run pytest
```

The suite truncates its target database and flushes the configured Redis DB.
Use a dedicated database and Redis DB 1 as shown.

## 8. Troubleshooting

| Symptom | Likely cause | Check |
|---|---|---|
| `503 REDIS_UNAVAILABLE` | Redis not running or wrong DSN | `docker compose ps`, `redis-cli -p 6380 ping` |
| `ready` reports DB error | Wrong port, database or credentials | `pg_isready -h localhost -p 5433` |
| `MissingGreenlet` at import/runtime | `greenlet` missing from environment | `uv sync` |
| Tests wipe seeded data | `TEST_DATABASE_URL` points at demo DB | Set a dedicated test database |
| Webhook 401 | Secret mismatch or raw body modified | Compare `X-Webhook-Signature` with HMAC of exact body |
| Hold 409 immediately | Seat already held or confirmed | Check `GET /api/v1/shows/{id}/seats` |

## 9. Not covered

TLS, reverse proxy, systemd unit, managed database configuration, backup and
restore procedures, multi-worker deployment, horizontal scaling and monitoring
are not part of this MVP. See `docs/security.md`.
