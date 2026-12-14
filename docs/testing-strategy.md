# Testing strategy

Tools: pytest, pytest-asyncio (auto mode), httpx. Tests run sequentially
(one process, no xdist) to respect the 8 GB memory limit.

## Layers

| Layer | Path | Needs infra? | Covers |
|---|---|---|---|
| Unit | `tests/unit/` | No | Seat label rules, state transitions, HMAC verify, TZ handling |
| Integration | `tests/integration/` | PostgreSQL + Redis | API flow, ownership, payment failure/timeout, webhooks, idempotency, cancel, Redis-down 503, WebSockets, waiting room |
| Concurrency | `tests/concurrency/` | PostgreSQL + Redis | The 10 mandated race scenarios + HTTP-level race |

Run order (cheap first):

```bash
uv run pytest tests/unit
uv run pytest tests/integration
uv run pytest tests/concurrency
uv run pytest            # full suite
```

## Fixtures

- `tests/conftest.py` builds the app from `Settings` pointed at
  `TEST_DATABASE_URL` / `TEST_REDIS_URL` (defaults to the compose services,
  Redis DB 1). `seed_demo_data=False`, sweeper off.
- `clean_db` truncates all tables and flushes Redis DB 1 per test.
- `show_id` creates a fresh movie/theatre/screen/show with 20 seats.
- Short-TTL tests build a second app with `hold_ttl_seconds=1`.

If PostgreSQL or Redis is not reachable, integration/concurrency tests
fail at setup. Start them first:

```bash
docker compose up -d postgres redis
```

## Concurrency scenarios (spec section 12C)

1. Two users, one seat — `test_01` plus HTTP-level `test_http_level_concurrent_holds`.
2. Twenty users, one seat — `test_02`.
3. Different seats — `test_03`.
4. Multi-seat hold — `test_04`.
5. Multi-seat all-or-nothing — `test_05`.
6. Expiry before payment — `test_06` (TTL=1s).
7. Concurrent confirm of one hold — `test_07`.
8. Duplicate webhook (concurrent) — `test_08`.
9. Redis unavailable — `test_09` (service) + integration 503 test (HTTP).
10. DB duplicate CONFIRMED seat — `test_10` (partial unique index).

Extra: late webhook success after expiry — `test_06b`.

Every race test also asserts `confirmed_seat_conflicts = 0`.

## Load tests

`loadtests/locustfile.py` (FastHttpUser). Results and analysis:
`docs/performance-report.md`. Raw CSVs land in `loadtests/results/`
(git-ignored). One phase at a time. See README for commands.

## Results at MVP delivery

- `tests/unit`: pass.
- `tests/integration`: pass (including WebSocket snapshot + seat.held,
  waiting-room admission).
- `tests/concurrency`: 12 passed.
- Full suite: **37 passed**. Ruff: clean.

Reproduce with `uv run pytest` while the compose services are up.
