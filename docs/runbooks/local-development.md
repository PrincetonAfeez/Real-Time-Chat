# Local development runbook

## From a clean clone

```bash
python -m pip install -r requirements-dev.txt
export DEBUG=1   # required for local SQLite; production defaults DEBUG off
python manage.py migrate
python manage.py seed_demo --superuser --messages 60
python manage.py runserver 127.0.0.1:8000
```

`runserver` serves ASGI because `daphne` is first in `INSTALLED_APPS`, so WebSockets work without
a second process. To exercise the production entry point directly:

```bash
python -m daphne -b 127.0.0.1 -p 8000 config.asgi:application
```

Seeded accounts (all with the password `password`):

| User | Workspace role | Room role in `#general` |
| --- | --- | --- |
| `owner` | Owner (`--superuser` → Django staff/superuser) | Owner |
| `admin` | Admin | Admin |
| `member` | Member | Participant |
| `reader` | Member | Read-only |

Sign in as two different users in two browsers (or one normal and one private window) to see
fan-out, presence, and typing indicators.

## With Postgres, Redis, and two workers

Copy `.env.example` → `.env`, set `PULSEROOM_SECRET_KEY`, and for demo accounts set
`SEED_DEMO=1` and `ALLOW_SEED_IN_PRODUCTION=1` (compose runs with `DEBUG=0`). Published ports
are loopback-only (`127.0.0.1:8010` / `8011`).

```bash
docker compose up --build
```

Compose starts Postgres, Redis, a one-shot `migrate` job (optionally `seed_demo
--no-superuser` when `SEED_DEMO=1`), two ASGI workers, and a `maintenance` container that
runs the cursor sweep daily. Sign in on both ports to confirm messages cross the Redis
channel layer between processes.

## Tests

```bash
pytest
pytest --cov --cov-report=term-missing
```

The suite runs against SQLite by default. To run it the way CI does:

```bash
DATABASE_URL=postgres://pulseroom:pulseroom@localhost:5432/pulseroom pytest
```

## Checks that CI will run

```bash
ruff check .
python manage.py makemigrations --check --dry-run
python manage.py check --deploy --fail-level WARNING
python manage.py verify_integrity
```

The `--deploy` check needs production-shaped settings; see
[`deployment.md`](deployment.md) for the environment it expects.

## Probes

- `GET /livez` - process is up. Never touches a dependency; safe for restart loops.
- `GET /healthz` - alias of `/livez`, kept for existing probes.
- `GET /readyz` - database, cache, and channel layer are all reachable. Returns 503 otherwise.
