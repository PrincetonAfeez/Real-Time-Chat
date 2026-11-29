# Scheduled jobs, caching, and shutdown

## There is no queue

PulseRoom has no task queue and no worker fleet. Every asynchronous concern is either a
**scheduled management command** or a **post-commit broadcast** that runs inline.

This is a deliberate boundary: introducing Celery or similar would add a broker, a worker
lifecycle, a retry policy, and a dead-letter story to a product whose only background work is a
handful of daily sweeps. Since there is no queue, there is no queue backlog to monitor and no
dead-letter queue to drain — and saying "we have DLQ handling" when there is no queue would be
scope dishonesty.

## The jobs

| Command | Cadence | Idempotent | Safe if it runs twice at once |
| --- | --- | --- | --- |
| `purge_delivery_cursors` | daily (compose `maintenance`) | yes | yes — a bounded `DELETE` by timestamp |
| `purge_orphan_attachments` | daily (compose `maintenance`) | yes | yes — locks each row and re-checks `message_id IS NULL` before delete |
| `apply_retention` | daily (compose `maintenance`) | yes | yes — redaction converges to the same state |
| `verify_integrity` | daily (compose `maintenance`) | yes | yes — read-only unless `--repair`; failures write `/tmp/pulseroom_verify_integrity_failed_at`; `/tmp/pulseroom_maintenance_last_success_at` is written only when every job in the loop succeeds |
| `backup_database` | nightly (operator/CI cron — **not** in compose `maintenance`) | yes | yes — writes a timestamped file |
| `restore_drill` | after each backup (operator/CI — **not** in compose `maintenance`) | yes | yes — scratch database only |

### Double execution

None of these needs a distributed lock: every one is convergent. Running `apply_retention` twice
redacts the same rows to the same state; running a purge twice deletes what is left. The one
command that mutates in a non-convergent way is `verify_integrity --repair`, which raises counters
to the observed maximum — also convergent, but it should be run deliberately by an operator rather
than on a schedule.

If you later add a job that is *not* convergent, it needs a lock before it needs a scheduler.

### Failure visibility

Each command exits non-zero on failure and writes to the structured log stream.
`verify_integrity` exits non-zero when an invariant is violated, and `restore_drill` exits
non-zero when a backup does not verify. Wire both exit codes to an alert — a silent cron failure
is how backups rot.

## Inline post-commit work

Broadcasts run in `transaction.on_commit`, inside the request that caused them. They are
best-effort: a channel-layer failure is caught and logged, never raised to the caller, because the
message is already durable and the client will pick it up on its next reconnect replay. That is
the "at-least-once, recovered by cursor" guarantee in [`../policies/slo.md`](../policies/slo.md),
not a queue with retries.

## Caching strategy and invalidation

The cache holds three things, all of them derived and all of them TTL-bounded:

| Key space | TTL | Invalidation |
| --- | --- | --- |
| `pulseroom:presence:room:<id>` | 75 s | expiry, plus explicit removal on disconnect |
| `pulseroom:typing:room:<id>` | 6 s | expiry, plus explicit clear on send or stop |
| `pulseroom:throttle:<scope>:<hash>` | window length | expiry, plus explicit reset on successful login |

**Nothing durable is cached, so there is no cache invalidation problem to solve.** Rooms,
messages, and memberships are always read from the database. Flushing the cache costs an empty
presence list until the next heartbeat and resets throttle counters; it can never serve stale
message content, because message content is never in there.

Presence uses a short cache lock around read-modify-write of each room map so concurrent workers
do not drop each other's updates. A contended lock degrades to a single unlocked write rather than
dropping the heartbeat.

## Graceful shutdown

Daphne handles `SIGTERM` by closing listening sockets and letting in-flight work finish. On
shutdown each `RoomConsumer.disconnect` runs: it removes the member from the presence roster,
broadcasts the updated roster, and leaves both channel groups.

Give the container **at least 30 seconds** of termination grace. Clients reconnect on their own
and catch up from their delivery cursor, so a rolling restart loses no messages — but a `SIGKILL`
skips the presence cleanup and leaves ghosts in the roster until their TTL expires.
