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
  safe for multiple instances. No code change is needed for correctness.
