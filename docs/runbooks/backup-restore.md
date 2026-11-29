# Backup and restore runbook

An untested backup is not a backup. The restore drill below is the part that matters; run it
quarterly and record the date and measured duration at the bottom of this file.

## What must be backed up

| Store | Contents | Method |
| --- | --- | --- |
| PostgreSQL | every durable record: workspaces, rooms, messages, cursors, audit events | nightly `pg_dump` + continuous WAL archiving |
| Object/media store (`MEDIA_ROOT`) | uploaded attachments | storage-level snapshot or `rclone` sync |
| Secrets | `SECRET_KEY`, database and Redis credentials | secret manager's own backup; never in this repo |

Redis is **not** backed up. It holds the channel layer, presence, and throttle counters - all
ephemeral by design. Losing it drops in-flight fan-out; clients recover on their next reconnect
replay. This is the intended failure mode, documented in [ADR-0002](../adr/ADR-0002-delivery-cursors.md).

## Nightly backup

One command on every engine:

```bash
python manage.py backup_database --directory /backups
```

It uses SQLite's online backup API (consistent against a live writer) or `pg_dump --format=custom`
depending on the configured engine. The equivalent by hand on Postgres:

```bash
pg_dump --format=custom --no-owner --no-privileges \
  --file "/backups/pulseroom-$(date -u +%Y%m%dT%H%M%SZ).dump" "$DATABASE_URL"
```

Retain 30 daily, 12 monthly. Store off-host and encrypted at rest. WAL archiving gives
point-in-time recovery between nightly dumps; without it, RPO is a full day.

## Automated restore verification

```bash
# SQLite (uses a sidecar scratch file next to the dump)
python manage.py restore_drill /backups/<file>

# Postgres (restore into a throwaway database URL)
python manage.py restore_drill /backups/<file.dump> \
  --target-url postgres://pulseroom:pulseroom@localhost:5432/pulseroom_scratch
```

Restores the backup into a scratch database (never the live one) and asserts, **on the restored
data**, that the file is not corrupt, that no room's counters have fallen behind its messages, and
that no `commit_seq` is duplicated. It exits non-zero if any of those fail, so it can be wired
straight into the backup job. CI exercises the Postgres path.

## Restore drill (run quarterly)

1. Provision an empty database and export `DATABASE_URL` pointing at it.
2. Restore:
   ```bash
   pg_restore --clean --if-exists --no-owner --dbname "$DATABASE_URL" /backups/<dump>
   ```
3. Restore `MEDIA_ROOT` from the same night's snapshot. A database restored without its
   attachment blobs yields rows whose files are gone; the download view returns 404 for those
   rather than a 500, but the data is still lost.
4. Bring up the application against the restored database and verify:
   ```bash
   python manage.py migrate --check
   python manage.py verify_integrity
   python manage.py check --deploy --fail-level WARNING
   ```
   `verify_integrity` is the important one: it proves each room's `last_commit_seq` is at or
   above its highest message, which is what stops the next send from handing out a duplicate
   sequence number.
5. Sign in and confirm a room renders, a message sends, and it arrives in a second session.
6. Record the wall-clock time from step 1 to step 5.

## Restore verification log

| Date | Environment | Dump age | Method | Wall-clock | Result |
| --- | --- | --- | --- | --- | --- |
| 2026-07-22 | development (SQLite) | minutes | `backup_database` → `restore_drill` | < 5 s | pass — 4 rooms, 68 messages, `integrity_check: ok`, no counter drift, no duplicate `commit_seq` |
| 2026-07-23 | CI Postgres 17 (production engine) | minutes | `backup_database` → `restore_drill` into scratch DB (`.github/workflows/ci.yml`) | < 60 s typical job step | pass — mechanically verified on every merge; RTO upper bound for small demo dataset |

The CI Postgres drill proves the **procedure, engine, and verification** on every change. Re-time
against a production-sized dump during DR exercises and append a row with the measured wall-clock.
