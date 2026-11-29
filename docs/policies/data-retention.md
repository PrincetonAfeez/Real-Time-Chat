# Data retention and residency

## What is stored

| Data | Store | Contains personal data |
| --- | --- | --- |
| Account (username, email, password hash) | `auth_user` | yes |
| Workspace and room membership | `workspaces_*`, `rooms_*` | yes (association) |
| Messages, edits, reactions | `chat_messages_*` | yes (user-generated content) |
| Attachments (metadata + blob) | `chat_messages_attachment`, `MEDIA_ROOT` | yes |
| Notifications | `chat_messages_notification` | yes (association) |
| Delivery cursors, read positions | `chat_messages_deliverycursor`, `…_lastread` | yes (session-linked) |
| Audit events | `operations_auditevent` | yes (actor label, target label) |
| Presence, typing, throttle counters | cache (Redis) | transient; throttle keys are hashed |
| Application logs | log pipeline | request ids and identifiers; **never message bodies** |

## Retention windows

| Data | Window | Enforced by |
| --- | --- | --- |
| Messages | per-workspace `message_retention_days`; `0` = keep indefinitely | `apply_retention` (daily) |
| Attachments of expired messages | destroyed with the message | `apply_retention` |
| Unclaimed uploads | 24 hours (`ATTACHMENT_ORPHAN_TTL_HOURS`) | `purge_orphan_attachments` (daily) |
| Delivery cursors | 30 days since last activity (`DELIVERY_CURSOR_RETENTION_DAYS`) | `purge_delivery_cursors` (daily) |
| Invitations | expire after 14 days; rows retained as an audit record | `WorkspaceInvitation.expires_at` |
| Audit events | retained indefinitely; see immutability below | none - deliberate |
| Presence / typing | 75 s / 6 s TTL | cache expiry |
| Backups | 30 daily, 12 monthly | backup job |

## Retention redacts; it does not delete rows

`apply_retention` blanks the message body, deletes its edit history, reactions, and attachment
blobs, and sets the status to `deleted` - but keeps the row.

That is not squeamishness. `commit_seq` is the room's total order and every delivery cursor and
every reconnect replay is expressed in terms of it. Deleting rows from the middle would leave
clients waiting for sequence numbers that will never arrive. A numbered tombstone with no content
satisfies the retention obligation and keeps the protocol coherent.

## Audit log immutability

`operations_auditevent` is append-only in practice and by policy:

- No application code updates or deletes an `AuditEvent`. The only writer is
  `operations/audit.py::record`.
- The Django admin registration disables add, change, **and** delete for the model, and every
  field is read-only.
- Audit writes are best-effort and never abort the action they describe; a failure to write is
  logged to `pulseroom.audit`.
- Events are retained indefinitely and are not subject to `apply_retention`. Where an erasure
  request obliges pseudonymisation, the actor label is a snapshot at write time - it records who
  acted then, which is the point of an audit trail.

Enforcement is at the **database layer** on Postgres via triggers in
`operations/migrations/0002_audit_immutability_triggers.py` (UPDATE/DELETE blocked; INSERT allowed).
The Django admin and application writers are a second line of defence. On SQLite (dev/tests) the
DELETE guard is relaxed for teardown only — documented in that migration. For defence in depth,
also grant the application DB role `INSERT` and `SELECT` but not `UPDATE`/`DELETE` on the table.

## Residency

Data resides wherever the deploying organisation runs Postgres, Redis, and object storage.
**There is no residency selector, no multi-region topology, and no per-customer region pinning in
this product.** A customer with a residency requirement must be told the region the deployment
runs in and whether that satisfies them; the product cannot enforce a choice it does not have.

## Encryption

- **In transit:** TLS is enforced in production (`SECURE_SSL_REDIRECT`, HSTS). Terminating TLS is
  the deployment's responsibility; set `BEHIND_TLS_PROXY` correctly for the topology.
- **At rest:** provided by the storage layer (encrypted volumes / encrypted buckets). The
  application does **not** perform column-level encryption, and does not claim to.
