# Redis design

Redis is the contention authority in TicketFlow. It stores short-lived seat
locks, waiting-room queues and pub/sub messages. PostgreSQL stores durable
facts.

## 1. Client and configuration

`app/core/redis.py:make_redis_client()` creates an `redis.asyncio.Redis` client
with `decode_responses=True` and configurable connect/socket timeouts
(`TICKETFLOW_REDIC_SOCKET_CONNECT_TIMEOUT` is not a real setting; the actual
names are `TICKETFLOW_REDIS_SOCKET_CONNECT_TIMEOUT` and
`TICKETFLOW_REDIS_SOCKET_TIMEOUT`, default 2 s and 3 s).

Compose starts Redis 7 with:

```text
--appendonly yes --maxmemory 128mb --maxmemory-policy noeviction
```

`noeviction` is deliberate: evicting a seat-lock key would silently free a
seat. With `noeviction`, a full Redis fails writes and the API returns 503.

## 2. Key conventions

| Pattern | Purpose | TTL |
|---|---|---|
| `seat_lock:{show_id}:{seat_label}` | One temporary seat reservation | `hold_ttl_seconds` (default 480) |
| `waiting:{show_id}` | Waiting-room sorted set; member = `user_id`, score = join time | Pruned lazily against hold TTL |
| `show:{show_id}:events` | Pub/sub channel for seat events | Not persisted |

The show ID is a UUID string and the seat label is the human label (`A1`).

## 3. Lua scripts

All multi-key operations run server-side so no client-side check-then-act race
exists.

### ACQUIRE_LUA

Checks every key with `EXISTS`; if any exists returns `0`. Otherwise sets every
key with `SET key token NX EX ttl` and returns `1`. `NX` protects against a key
appearing between the check and the set.

### RELEASE_LUA

For each key, deletes it only when `GET` equals the owner token; returns the
number released. A request that does not own the lock cannot release it.

### VERIFY_LUA

Returns `1` only when every key still holds the given owner token; otherwise
`0`. Used before confirm and on webhook settlement.

## 4. Failure behaviour

All scripts catch `aioredis.RedisError` and raise `SeatLockUnavailable`.
Callers convert it to `RedisUnavailableError` (HTTP 503, `REDIS_UNAVAILABLE`)
for holds and confirm, and to `ApiError(503, ...)` for seat reads and the
waiting room. `EventService.publish()` only logs Redis failures — a broken
event transport never breaks a booking.

The audit exercised a Redis endpoint on an unused port: hold and seat reads
returned 503 and no hold row was written.

## 5. Lock lifecycle

```text
acquire (Lua, all-or-nothing)
  -> hold row committed in PostgreSQL
  -> confirm verifies ownership, commits booking, then releases (Lua)
  -> or hold expires by TTL
  -> or explicit DELETE /holds/{id} releases with token check
```

If Redis is flushed mid-hold, the lock key disappears while the hold row
remains ACTIVE. Confirm then fails with `HOLD_NOT_OWNED` (fail closed); the
hold is not reconstructed from PostgreSQL. This is deliberate.

## 6. Seat-state reporting

`seat_service.list_show_seats()` loads confirmed labels from PostgreSQL, then
reads all lock keys with `MGET` and their TTLs through a non-transactional
pipeline. A seat is:

- `CONFIRMED` if a confirmed `booking_seats` row exists,
- `HELD` if a Redis key with a positive TTL exists,
- `AVAILABLE` otherwise.

`expires_at` for a held seat is computed from the Redis TTL, so it cannot drift
from the reservation window by client clock differences.

## 7. Waiting room

The waiting room uses one sorted set per show (`waiting:{show_id}`). Scores come
from `_next_score()` in `app/services/waiting_room_service.py`, a monotonic
guard that prevents a backwards wall-clock step from reordering joins inside
one process. Entries older than `hold_ttl_seconds` are pruned on each join and
status call. `ZADD ... NX` makes re-joining idempotent.

This queue is UI admission control only. It never grants seat rights and does
not throttle `POST /holds`.

## 8. Multi-process behaviour

Redis locks, the PostgreSQL partial index and Redis pub/sub work across
processes. The waiting-room monotonic score guard is process-local, so a
multi-worker deployment could produce tied or out-of-order scores under a
clock step. The WebSocket connection manager is also process-local; cross-
process event delivery relies on the Redis pub/sub subscriber.
