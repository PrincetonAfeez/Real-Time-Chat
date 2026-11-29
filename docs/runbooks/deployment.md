# Deployment and rollback runbook

## Required environment

`config/settings.py` refuses to start with an unsafe production configuration. These are the
variables it validates, not suggestions:

| Variable | Required when | Guard |
| --- | --- | --- |
| `DEBUG=0` | production | everything below only applies when off (`DEBUG` defaults **off**) |
| `SECRET_KEY` | `DEBUG=0` | must not be the checked-in dev key; ≥50 chars, ≥5 distinct |
| `ALLOWED_HOSTS` | `DEBUG=0` | must be non-empty |
| `CSRF_TRUSTED_ORIGINS` | `DEBUG=0` | must include scheme (e.g. `https://chat.example.com`) |
| `SUPPORT_EMAIL` | `DEBUG=0` | must not be `*@example.com` |
| `REDIS_URL` | `DEBUG=0` | required unless `ALLOW_INMEMORY_CHANNEL_LAYER=1` |
| `DATABASE_URL` | `DEBUG=0` | required; SQLite is only allowed when `DEBUG=1` |
| `BEHIND_TLS_PROXY` | when a reverse proxy terminates TLS | defaults **off**; set `1` only behind a trusted proxy that overwrites `X-Forwarded-*` |
| `REQUIRE_MFA_FOR_STAFF` | production default `1` | staff/superuser must enroll TOTP |
| `REQUIRE_MFA` | public exposure | set `1` to require MFA for every account |
| `AWS_STORAGE_BUCKET_NAME` | multi-host media | optional S3-compatible shared storage |

Generate a key with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

The full list, with defaults, is in [`.env.example`](../../.env.example).

Failing to set any of these does not degrade quietly - the process refuses to boot with an
`ImproperlyConfigured` naming the variable. That is deliberate: a chat product running on a
shared, published secret key is worse than a chat product that is down.

## Release procedure

1. **Build.** `docker build -t pulseroom:$GIT_SHA .` The image runs `collectstatic` with
   `DEBUG=0` so the WhiteNoise manifest exists; a build that skips this 500s on every page.
2. **Migrate.** Run `python manage.py migrate --noinput` as a one-shot job *before* new workers
   start. Migrations must be expand-only (see below).
3. **Verify.** `python manage.py check --deploy --fail-level WARNING` and
   `python manage.py verify_integrity`.
4. **Roll workers.** Replace ASGI workers one at a time. `/readyz` must return 200 before a
   worker takes traffic; `/livez` is what the restart loop watches.
5. **Watch.** Error rate and `pulseroom.*` log volume for 15 minutes (see
   [`observability.md`](observability.md)).

## Migration safety: expand, then contract

WebSocket clients stay connected across a deploy, so old and new code run against the same
schema simultaneously. Every migration must therefore be safe for the *previous* release:

- **Expand** (safe now): add nullable columns, add tables, add indexes concurrently, add
  constraints as `NOT VALID` then validate.
- **Contract** (a later release, after all workers are on the new code): drop columns, drop
  tables, tighten nullability.

Never combine the two in one release. A dropped column takes down every still-running old
worker instantly.

## Rollback

Rollback is **image rollback, not migration rollback**:

1. Redeploy the previous image tag. Because migrations are expand-only, the previous code runs
   against the newer schema without changes.
2. If the bad release included a *contract* migration, the previous image cannot run - roll
   forward with a fix instead, or restore from backup per
   [`backup-restore.md`](backup-restore.md).
3. Announce in the incident channel per [`incident-response.md`](incident-response.md).

The feature-flag environment variables (`FEATURE_*`) let a specific surface be switched off
without any deploy at all - that is the first lever to reach for, ahead of a rollback.

## Public deploy (TLS)

Use [`docker-compose.prod.yml`](../../docker-compose.prod.yml) with
[`ops/Caddyfile`](../../ops/Caddyfile). It publishes **only** Caddy on 80/443; app, Postgres,
and Redis stay on the internal network. Set at least:

```bash
export PULSEROOM_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')"
export POSTGRES_PASSWORD="$(python -c 'import secrets; print(secrets.token_urlsafe(24))')"
export PULSEROOM_DOMAIN=chat.example.com
export SUPPORT_EMAIL=security@example.com
export REQUIRE_MFA=1
# Recommended for multi-worker durability:
# export AWS_STORAGE_BUCKET_NAME=…
# export ATTACHMENT_SCAN_COMMAND='clamdscan --no-summary --fdpass'

docker compose -f docker-compose.prod.yml up --build -d
```

DNS for `PULSEROOM_DOMAIN` must point at the host before Caddy can mint certificates.

## Go-live checklist

1. CI green, including the production image build and runtime security probe jobs.
2. `DEBUG=0`, strong secrets, real `SUPPORT_EMAIL`, `CSRF_TRUSTED_ORIGINS`, `BEHIND_TLS_PROXY=1`.
3. `REQUIRE_MFA=1` (or accept staff-only MFA and document it).
4. Shared media (`AWS_STORAGE_BUCKET_NAME` or a single shared volume) when running ≥2 workers.
5. Nightly backups land off-box; run `restore_drill` once and log it in
   [`backup-restore.md`](backup-restore.md).
6. Wire [`ops/alertmanager.yml`](../../ops/alertmanager.yml) to a real pager.
7. Complete DPIA §8.2 controller adoption in [`../policies/dpia.md`](../policies/dpia.md)
   (product §8.1 is already signed in-repo).
8. Smoke: HTTPS login, MFA enroll, cross-worker message, attachment download, `/readyz`.

## Pre-production verification

There is no separate staging deployment defined in this repository. The documented pre-prod gate
is: CI green (lint, `--deploy` check, missing-migration check, full suite, integrity check,
image build, runtime security probe) plus a `SEED_DEMO=1 ALLOW_SEED_IN_PRODUCTION=1 docker compose
up --build` run of the **loopback** demo stack, signed into on both worker ports, with a message
sent and received across processes. Never enable `SEED_DEMO` on a network-exposed host.
