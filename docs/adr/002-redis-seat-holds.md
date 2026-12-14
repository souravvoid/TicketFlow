# ADR 002: Atomic Redis seat holds with Lua scripts

Status: Accepted (MVP).

## Context

Thousands of users may request the same seat. A seat needs exactly one
owner for 8 minutes. Multi-seat requests must be all-or-nothing.
A release must never delete another user's lock.

## Decision

- Locks live in Redis: `seat_lock:{show_id}:{seat_id}`, value = owner token,
  `EX 480`.
- Acquire, release, and verify run as server-side Lua scripts
  (`app/core/redis.py`). Each script is atomic: no client-side
  check-then-act race exists.
- Release and verify compare the token inside the same script.
- Redis memory policy is `noeviction`. Redis must never evict a lock key.
  When full, writes fail and the API returns 503 (fail closed).
- PostgreSQL keeps a durable `seat_holds` row (labels, token, expiry).
  Redis remains the contention authority; PostgreSQL is the audit trail.

## Alternatives considered

| Option | Why rejected |
|---|---|
| `SET NX` per seat from the client | Partial acquisition on failure; needs rollback logic that can race. |
| Redis lock library | Extra dependency; single-key semantics do not give multi-seat atomicity. |
| PostgreSQL advisory locks only | Couples hold latency to DB tx and complicates TTL countdowns from Redis. |
| `volatile-ttl` eviction | Can evict the soonest-expiring lock key — a silent correctness loss. |

## Consequences

- (+) Exactly one winner under concurrency (proven by tests 01/02/11).
- (+) Remaining time comes from Redis TTL, never from the client clock.
- (−) Redis is on the critical path. Down = 503 by design.
- (−) Lua scripts must stay small and focused.
