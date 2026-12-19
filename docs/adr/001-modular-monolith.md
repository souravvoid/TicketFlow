# ADR 001: Modular monolith, one process

Status: Accepted (MVP).

## Context

The MVP must run on an 8 GB Fedora laptop with integrated graphics.
Only PostgreSQL and Redis may run as containers. Two days of work.

## Decision

One FastAPI application. Internal modules follow the layers
api → services → models. Uvicorn runs a single worker.

## Consequences

- (+) Lowest memory use. One pool, one Redis client, one event loop.
- (+) Simple debugging and tests. No service discovery.
- (−) Throughput is bounded by one process (≈40 req/s measured under
  load on this host; see docs/performance-report.md).
- Later: add workers/processes behind a balancer. Redis locks, the
  PostgreSQL partial index, and Redis Pub/Sub already make the design
  safe for multiple instances. No code change is needed for booking
  correctness. Some process-local state is not shared: the WebSocket
  connection manager and event dedupe set, and the waiting-room monotonic
  score guard (see `docs/websocket-events.md` and `docs/redis-design.md`).

## Alternatives considered

| Option | Why rejected |
|---|---|
| Separate services for hold, payment and catalogue | More processes than the 8 GB host can comfortably run in two days. |
| Celery or another task worker | The only scheduled job is the hold sweeper; one `asyncio` task is enough. |
| Kafka or an external broker | No requirement that survives the MVP; pub/sub is provided by Redis. Not implemented. |

## Trade-offs

Single process keeps memory low and debugging simple, but caps throughput and
latency. Measured throughput plateaued near 40 req/s with p95 up to 15 s at
500 users on the shared host (`docs/performance-report.md`).

## Implementation references

- `app/main.py` — `create_app()`, lifespan and `_sweeper()`.
- `app/api/` — routers included with the `/api/v1` prefix.
- `app/services/` — all business logic.
- `docker-compose.yml` — one app profile, PostgreSQL and Redis containers.
