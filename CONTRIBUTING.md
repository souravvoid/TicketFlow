# Contributing to TicketFlow

TicketFlow is a local-testing MVP. Contributions should keep it small,
correct and reproducible. Do not add features that are not backed by a test.

## Development setup

1. Install Python 3.12 and `uv`.
2. Start Podman or Docker and bring up the services:

   ```bash
   systemctl --user start podman.socket
   export DOCKER_HOST=unix:///run/user/$(id -u)/podman/podman.sock
   docker compose up -d postgres redis
   ```

3. Create a local environment file and install dependencies:

   ```bash
   cp .env.example .env
   uv sync
   uv run alembic upgrade head
   ```

4. Run the app:

   ```bash
   uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```

## Test conventions

- Keep the existing layers: `tests/unit` (no infrastructure),
  `tests/integration` (real PostgreSQL + Redis) and `tests/concurrency`.
- Tests run sequentially. Do not add xdist; the project targets a low-memory
  machine.
- Integration and concurrency fixtures truncate all tables and flush Redis
  DB 1. Always point `TEST_DATABASE_URL` at a dedicated test database:

  ```bash
  export TEST_DATABASE_URL=postgresql+asyncpg://ticketflow:<password>@localhost:5433/ticketflow_test
  export TEST_REDIS_URL=redis://localhost:6380/1
  ```

- A concurrency test must assert the invariant directly, not only an HTTP
  status. Use `assert_no_confirmed_conflicts()` from
  `tests/concurrency/test_concurrency.py` as the pattern.
- Do not change a test to make a failing implementation pass.

## Code conventions

- Routers stay thin; logic lives in `app/services/`.
- Use `Depends(...)` providers from `app/api/deps.py` and `app/core/database.py`
  rather than reading `request.app.state` inside a route.
- Keep Redis operations inside Lua scripts when more than one key is involved.
- Keep money as integer minor units.
- Run `uv run ruff check app tests` before opening a change.

## Scope of changes

- Preserve the two-layer correctness model: Redis locks for contention,
  PostgreSQL partial unique index for the final invariant.
- Do not introduce a broker, external payment provider or auth system without
  an architecture decision record and tests.
- Update the relevant document in `docs/` when behaviour changes.

## Commit and review

- One concern per commit; include the test command and result in the message.
- Do not rewrite existing history.
- Report security issues privately as described in `SECURITY.md`.
