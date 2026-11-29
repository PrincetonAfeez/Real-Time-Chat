# Disaster recovery

## Targets

| Metric | Target | Basis |
| --- | --- | --- |
| **RTO** (time to serve traffic again) | 4 hours | provision + `pg_restore` of a full dump + media sync + smoke test |
| **RPO** (acceptable data loss) | 5 minutes with WAL archiving; 24 hours without | WAL segments ship continuously; nightly dump alone is the fallback |

These are single-region targets. There is no warm standby and no multi-region topology in this
repository - see the accepted limitations in [`../README.md`](../README.md).

## Scenarios

### 1. Redis is gone

**Impact:** live fan-out stops. Sends still commit; readers stop receiving fragments until they
reconnect. Presence and typing indicators go blank. Login throttling falls back to per-process.

**Response:** replace the instance and point `REDIS_URL` at it. No data recovery is needed -
Redis holds nothing durable. Clients reconnect and `reconnect.catchup` replays from the
server-recorded delivery cursor, so no message is lost.

**Verify:** `/readyz` returns 200; send a message and confirm a second session receives it.

### 2. A worker is gone

**Impact:** the sockets on that worker drop. Nothing durable is affected.

**Response:** the orchestrator replaces it. Clients reconnect automatically and catch up.

### 3. The database is gone

**Impact:** total outage.

**Response:** follow [`backup-restore.md`](backup-restore.md), then redeploy the *matching*
application image (not necessarily the newest - restore the image that was live when the dump was
taken, or a newer one, never an older one whose code predates the schema).

**Verify:** `python manage.py verify_integrity` must pass before traffic is admitted. If a room's
counters are behind its messages, run `verify_integrity --repair` before opening up; otherwise the
next send in that room collides with an existing `commit_seq`.

### 4. The region is gone

Out of scope for this deployment. Recovery is "rebuild in another region from the off-site
backup", which is the RTO above plus provisioning time. If a shorter RTO is contractually
required, that requires a topology this repository does not implement, and the honest answer to
a customer is that it is not supported today.

## After any recovery

1. `verify_integrity` clean.
2. Confirm the audit trail is intact: `AuditEvent` rows should be continuous up to the dump time.
3. Write an incident record per [`incident-response.md`](incident-response.md), including
   measured RTO and RPO against the targets above.
