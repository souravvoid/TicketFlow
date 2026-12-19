# Load testing

## 1. Harness

`loadtests/locustfile.py` defines `TicketFlowUser(FastHttpUser)` with a weighted
task set:

- `GET /api/v1/shows/{id}/seats` — weight 3
- `POST /api/v1/holds` — weight 2
- `GET /health` — weight 1

Each simulated user picks a unique `X-User-Id`, resolves a show ID at startup
(from `SHOW_ID` or the first show returned by `GET /api/v1/shows`), and chooses
a random seat label from a 10x20 map (A1-J20).

A `409` from `POST /holds` is recorded as a successful request because it is
the expected contention outcome. A `201` creates a real hold row. The harness
does **not** check database state; the zero-double-booking claim came from a
separate manual SQL check documented in `docs/performance-report.md`.

## 2. Running a phase

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 &
uv run locust -f loadtests/locustfile.py --headless -u 50 -r 10 -t 20s \
  --csv loadtests/results/run50 --host http://127.0.0.1:8000
```

Run one phase at a time. Reset hold rows and flush Redis between phases so all
200 seats start free. Keep available memory above 1.5 GB.

## 3. Measured results (from committed CSV files)

| Users | Spawn/s | Requests | Failures | Req/s | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 50 | 10 | 587 | 0 | 29.8 | 1200 | 2800 | 4100 | 5728 |
| 100 | 25 | 696 | 0 | 35.9 | 1700 | 5900 | 9300 | 15048 |
| 200 | 50 | 730 | 0 | 37.3 | 2900 | 10000 | 14000 | 17543 |
| 500 | 100 | 814 | 0 | 41.7 | 3200 | 15000 | 17000 | 17474 |

Failures/exceptions CSVs are empty in all four phases. These numbers were
recomputed directly from `loadtests/results/run*_stats.csv` during the audit
and match `docs/performance-report.md`.

## 4. Holds won versus rejected (report figures)

| Users | POST holds | Won (201) | Rejected (409) | Double-booked |
|---:|---:|---:|---:|---:|
| 50 | 178 | 125 | 53 | 0 |
| 100 | 210 | 146 | 64 | 0 |
| 200 | 187 | 131 | 56 | 0 |
| 500 | 162 | 125 | 37 | 0 |

These counts are from the written report, not recomputed from CSVs. The CSVs
record response totals, not the DB hold count per phase.

## 5. Targets and what was actually tested

| Target | Status |
|---|---|
| 50 concurrent users | Executed |
| 100 concurrent users | Executed |
| 200 concurrent users | Executed |
| 250 concurrent users | **Not executed** |
| 500 concurrent users | Executed |
| 2,000 concurrent users / requests | **Not executed** |
| p95 and p99 latency | Measured at 50/100/200/500 users only |
| Zero double bookings | Reported from manual SQL checks; no committed verification script |

"Concurrent users" here means Locust users spawned against one application
process. Total requests across a 20-second phase are in the table above; they
are not the same as concurrent requests.

## 6. Interpretation

Correctness held at every executed level: no Locust failures and no reported
confirmed-seat conflicts. Latency grew sharply with users, and throughput
plateaued near 40 req/s. The report attributes this to a saturated database
pool, an un-cached 200-seat read plus Redis pipeline per request, and Locust
sharing the host CPU with the server. These are hypotheses in the report, not
profiler-confirmed root causes.

## 7. Evidence retention

`*.csv` is ignored by `.gitignore`, so the raw CSVs are local files and are not
part of the committed repository. To make load evidence reproducible, either
force-add selected CSVs or commit a script that regenerates them.
