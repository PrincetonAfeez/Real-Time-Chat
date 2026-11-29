# PulseRoom

Workspace chat built on Django Channels, with HTML fragments pushed over a WebSocket by HTMX.
Messages are durable before they are broadcast, ordered by a gap-free per-room sequence, and
idempotent on retry — reconnecting clients catch up via contiguous ascending replay pages
from a server-side delivery cursor (and periodic catch-up while connected).

## Quickstart

```bash
python -m pip install -r requirements-dev.txt
# DEBUG defaults off (production-safe). Local SQLite needs it on:
set DEBUG=1
python manage.py migrate
python manage.py seed_demo --superuser --messages 60
python manage.py runserver 127.0.0.1:8000
```

On Unix shells use `export DEBUG=1` instead of `set DEBUG=1`.

Open <http://127.0.0.1:8000/>. Seeded accounts (password `password` for all):

| User | Workspace role | Role in `#general` |
| --- | --- | --- |
| `owner` | Owner (`--superuser` also makes them a Django superuser) | Owner |
| `admin` | Admin | Admin |
| `member` | Member | Participant |
| `reader` | Member | Read-only |

Sign in as two of them in separate browsers to see fan-out, presence, and typing indicators.

With Postgres, Redis, and two ASGI workers: copy `.env.example` to `.env`, set
`PULSEROOM_SECRET_KEY`, and for a local walkthrough set `SEED_DEMO=1` and
`ALLOW_SEED_IN_PRODUCTION=1` (never on a network-exposed host). Ports bind to loopback only.

```bash
docker compose up --build
```

`127.0.0.1:8010` and `127.0.0.1:8011` (loopback only) are separate worker processes sharing
one Redis channel layer, so cross-process fan-out is exercised rather than assumed. Compose
seed never grants Django superuser; use `createsuperuser` if you need admin. Tenant retirement:
`python manage.py soft_delete_workspace <slug> --actor <owner>`.

**Public deploy:** use `docker compose -f docker-compose.prod.yml up --build -d` with
`PULSEROOM_DOMAIN`, `SUPPORT_EMAIL`, and strong secrets — see
[`docs/runbooks/deployment.md`](docs/runbooks/deployment.md).

## What it does

**Messaging.** Send, edit within a window, delete, react. Threaded replies one level deep, kept
out of the main timeline. Pinned messages. `@mention` and `@here`, resolved only to people who can
actually see the room. Full-history pagination with scroll anchoring.

**Realtime.** Presence and typing indicators (ephemeral, cache-backed). Reconnect catch-up from a
server-side delivery cursor. Per-connection rate limiting and frame size caps. Room-scoped
events and fan-out re-check authorization (30s TTL); revoked members are closed on the next
check rather than remaining on idle sockets indefinitely.

**Workspaces.** Public, private, and direct-message rooms. Workspace roles (owner/admin/member/
guest) and room roles (owner/admin/participant/read-only). Per-member mutes. Room archive, lock,
and delete. Single-use, hashed invitation links.

**Files.** Attachments with an extension allow-list, size caps, sanitised filenames, and
authorization-checked downloads — never a public bucket.

**Search and inbox.** Message search scoped to what you can read. A notification inbox for
mentions and thread replies, re-scoped on read so a room you lost access to disappears from it.

**Security.** TOTP two-factor authentication with single-use recovery codes (required for staff
when `DEBUG=0`, optionally required for every account via `REQUIRE_MFA`); per-username and
per-IP login throttling; a Content-Security-Policy with no `unsafe-inline`; an audit trail that
is append-only *in the database*, not just in code.

**Operations.** Workspace-scoped API tokens. A small read/write JSON API. Per-workspace retention.
GDPR export/erasure and data-subject-request tooling. Verified backup and restore (`backup_database`
→ `restore_drill`, run in CI). Structured JSON logs with request correlation, liveness/readiness
probes, and integrity verification.

## Documentation

Everything operational lives in [`docs/`](docs/README.md) — deployment and rollback, backups and
the restore drill, disaster recovery targets, incident response, on-call, SLOs, security posture,
retention, data subject requests, and the [integration API](docs/api/README.md) with an
[OpenAPI spec](docs/api/openapi.yaml).

Architecture decisions are in [`docs/adr/`](docs/adr/).

The [accepted limitations](docs/README.md#what-this-product-does-not-attempt) section says what
this product deliberately does not do — no self-service signup, no SSO, no email, single region.
Optional upload scanning is available via `ATTACHMENT_SCAN_COMMAND`. Read the limitations before
assuming a gap is a bug.

## Tests

```bash
pytest                                   # 827 tests
pytest --cov --cov-report=term-missing   # ~95% statement coverage
ruff check .
bandit -c pyproject.toml -r .            # static security scan
pip-audit -r requirements.txt -r requirements-dev.txt   # dependency CVEs
```

The suite covers the WebSocket consumer end-to-end through a real communicator, the authorization
matrix, sequence and idempotency invariants, tenant isolation, the API contract, MFA and the login
challenge, database-level audit immutability, constant-query capacity guards, backup/restore
verification, and the governance surfaces.

## Configuration

All configuration is environment-driven; see [`.env.example`](.env.example). Production refuses to
start on the development secret key, on a low-entropy key, without `ALLOWED_HOSTS`, or without
Redis — see [`docs/runbooks/deployment.md`](docs/runbooks/deployment.md).

## Licence

Proprietary — all rights reserved. See [LICENSE](LICENSE). Swap in an OSI-approved licence there
before open-sourcing.
