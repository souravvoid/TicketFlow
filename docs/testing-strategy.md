# Testing strategy

Tools: pytest 9.2, pytest-asyncio 1.5 (auto mode), HTTPX 0.29. Tests run
sequentially in one process to respect the low-memory target.

## 1. Layers

| Layer | Path | Needs infrastructure | Covers |
|---|---|---|---|
| Unit | `tests/unit/` | No | Seat label rules, state transitions, HMAC verify, timezone handling, waiting-room score monotonicity |
| Integration | `tests/integration/` | PostgreSQL + Redis | API flow, ownership, payment failure/timeout, webhooks, idempotency, cancel, Redis-down 503, WebSocket, waiting room |
| Concurrency | `tests/concurrency/` | PostgreSQL + Redis | The 10 race scenarios plus HTTP-level race and late webhook after expiry |

## 2. Run order

```bash
uv run pytest tests/unit
uv run pytest tests/integration
uv run pytest tests/concurrency
uv run pytest
uv run ruff check app tests
```

Use a dedicated test database and Redis DB so the demo database is untouched:

```bash
podman exec ticketflow-postgres createdb -U ticketflow ticketflow_test
export TEST_DATABASE_URL=postgresql+asyncpg://ticketflow:<password>@localhost:5433/ticketflow_test
export TEST_REDIS_URL=redis://localhost:6380/1
```

`tests/conftest.py` builds the app with `seed_demo_data=False`, sweeper off and
the HMAC secret `test-webhook-secret`. `clean_db` truncates all tables and
flushes the configured Redis DB. `show_id` creates a fresh 20-seat show.
Short-TTL tests build a second app with `hold_ttl_seconds=1`.

## 3. Race scenarios

1. Two users, one seat — `test_01` and `test_http_level_concurrent_holds`.
2. Twenty users, one seat — `test_02`.
3. Different seats — `test_03`.
4. Multi-seat hold — `test_04`.
5. Multi-seat all-or-nothing — `test_05`.
6. Expiry before payment — `test_06` (TTL = 1 s).
7. Concurrent confirm of one hold — `test_07`.
8. Duplicate webhook delivered concurrently — `test_08`.
9. Redis unavailable — `test_09` plus integration HTTP test.
10. DB duplicate `CONFIRMED` seat — `test_10`.

Extra: late webhook success after expiry — `test_06b`. Every race test also
asserts `confirmed_seat_conflicts = 0`.

## 4. Actual audit results (19 Dec 2026)

| Command | Exit | Result |
|---|---:|---|
| `uv run pytest tests/unit` | 0 | 11 passed |
| `uv run pytest tests/integration` | 0 | 14 passed in 3.52 s |
| `uv run pytest tests/concurrency` | 0 | 12 passed in 5.30 s |
| `uv run pytest` | 0 | 37 passed in 8.72 s |
| `uv run ruff check app tests` | 0 | All checks passed |

No tests were skipped, failed or modified during the audit. Environment:
PostgreSQL 16 and Redis 7 healthy via rootless Podman; Python 3.12, FastAPI
0.168.0, SQLAlchemy 2.1.10, Redis client 8.2.1.

## 5. Ad-hoc probes executed during audit

The following were run from temporary scripts outside the repository against
the same isolated test database. They are **not** part of the committed suite,
so another engineer must reproduce them manually.

- 100 users, one seat, `asyncio.gather` in one loop tick: 1 × 201, 99 × 409,
  zero database conflicts.
- Overlapping seat sets: `[A1,A2]` won, `[A2,A3]` rejected, `[A3,A4]` won.
- Redis TTL expiry with sweeper disabled: after 1.3 s the Redis key was gone,
  the first hold row still read `ACTIVE`, and a second user acquired the seat,
  producing a second ACTIVE row.
- 20 confirms at the expiry boundary: 1 × 201, 14 × 409, 5 × 410, one booking,
  zero database conflicts.
- Same confirm idempotency key with `success` then `failure`: original booking
  returned both times.
- Two users sending the same `POST /payments` key: identical payment row
  returned to both.

## 6. Not covered

- 100-user and 2,000-user races are not committed as tests.
- Multi-worker WebSocket and waiting-room behaviour.
- Automated fault injection for a crash between the payment commit and the
  booking finalisation commit.
- Reconciliation worker for webhooks recorded with
  `reconciliation_required_redis_unavailable`.
- 250-user and 2,000-user load phases.

## 7. Load tests

See `docs/load-testing.md` and `docs/performance-report.md`. Raw CSVs are
git-ignored and therefore not in the repository.
