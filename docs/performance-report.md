# Performance report (real measurements)

> **Audit verification (19 Dec 2026):** the aggregated rows in the four CSV
> files were recomputed directly and match the table below exactly (requests,
> failures, req/s, p50, p95, p99 and max). Failure and exception CSVs are empty
> in all four phases. Two caveats: (1) `*.csv` is git-ignored, so these files
> are local evidence and are not committed; (2) the "holds won vs rejected"
> counts and the `confirmed_seat_conflicts = 0` claim come from the written
> report and manual SQL checks, not from a committed script reproducible from
> the CSVs. Phases executed: 50, 100, 200 and 500 users. There was no 250-user
> phase and no 2,000-user or 2,000-request test.

Date: 14 Dec 2026. Machine: Fedora KDE, 8 GB RAM (7.4 GiB visible),
12 threads, Docker daemon unavailable — services ran via rootless Podman
(`DOCKER_HOST=unix:///run/user/1000/podman/podman.sock`) with the same
compose file and images.

Setup: one Uvicorn worker, PostgreSQL pool 5+10, Redis DB 0, demo show
with 200 seats. Between phases, hold rows were deleted and Redis flushed,
so each phase started with all 200 seats free.

Method (per phase): `locust --headless -u N -r R -t 20s`, tasks weighted
GET seats (3) : POST holds (2) : GET /health (1), wait 0.05–0.3 s.
A 409 hold response is expected contention and is recorded as a completed
request by the locustfile; 201 responses created real hold rows.

## Aggregated results (Locust CSV, row "Aggregated")

| Users | Spawn/s | Requests | Failures | Req/s | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 50 | 10 | 587 | 0 | 29.8 | 1200 | 2800 | 4100 | 5728 |
| 100 | 25 | 696 | 0 | 35.9 | 1700 | 5900 | 9300 | 15048 |
| 200 | 50 | 730 | 0 | 37.3 | 2900 | 10000 | 14000 | 17543 |
| 500 | 100 | 814 | 0 | 41.7 | 3200 | 15000 | 17000 | 17474 |

## Per-endpoint (p50 / p95 / p99 ms)

| Users | GET /health | GET seats | POST holds |
|---:|---|---|---|
| 50 | 160 / 360 / 420 | 1200 / 2900 / 4600 | 1500 / 3100 / 3500 |
| 100 | 140 / 300 / 390 | 2600 / 6300 / 9200 | 1300 / 5700 / 9200 |
| 200 | 140 / 300 / 430 | 4400 / 10000 / 11000 | 1300 / 9300 / 14000 |
| 500 | 130 / 320 / 410 | 5700 / 13000 / 17000 | 1100 / 8800 / 11000 |

## Holds won vs rejected

Successful holds = hold rows created in the phase (counted at reset).
Rejected = POST holds requests − successful (409 responses).

| Users | POST holds reqs | Won (201) | Rejected (409) | Double-booked |
|---:|---:|---:|---:|---:|
| 50 | 178 | 125 | 53 | 0 |
| 100 | 210 | 146 | 64 | 0 |
| 200 | 187 | 131 | 56 | 0 |
| 500 | 162 | 125 | 37 | 0 |

Correctness invariant after every phase:
`confirmed_seat_conflicts = 0` (group-by check on `booking_seats`).

## Reading of these numbers (honest)

- Correctness held at every load level. Zero Locust failures, zero
  duplicate confirmed seats. Most hold attempts after the first seconds
  hit an already-taken seat and exercise the atomic-reject path.
- Latency is poor and grows with users. GET /health stays fast
  (p50 ≈ 140 ms), so the bottleneck is application work, not the network.
  Likely causes: the DB connection pool (15) is saturated because sessions
  stay checked out across Redis calls; the seat-list endpoint loads all
  200 seats plus a Redis pipeline per request; and Locust shares the same
  host/CPU with the server. Throughput plateaus near 40 req/s for the
  same reason.
- 2,000 users were **not** attempted. At 500 users p50 was already
  3.2 s on this machine; more users would measure queueing, not the
  design. The attempt the spec allows ("only if resources permit") was
  judged not to permit it.

## First fixes before any scale claim

1. Shorten session scope: fetch seats, release the session, then Redis.
2. Cache the seat map per show (it changes only on screen edits).
3. Raise pool only after measuring; add `pool_timeout` metrics.
4. Run Locust on a separate machine; run multiple Uvicorn workers.
5. Paginate or delta-sync the seat endpoint for large screens.

## Resource use during tests

- PostgreSQL container: ≈23 MiB / 512 MiB. Redis: ≈6 MiB / 256 MiB.
- Host available memory stayed ≥1.8 GiB during all phases.
- Raw CSVs: `loadtests/results/run{50,100,200,500}_stats.csv`.
