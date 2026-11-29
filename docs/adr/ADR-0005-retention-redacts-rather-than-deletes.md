# ADR-0005: Retention and erasure redact rows; they do not delete them

## Context

Both the per-workspace retention window and a right-to-erasure request want message content gone.
The obvious implementation is `DELETE FROM message WHERE …`.

That breaks the protocol. `commit_seq` is the room's gap-free total order; delivery cursors,
reconnect replay, and the `since_seq` API cursor are all expressed in terms of it. Deleting rows
from the middle leaves every client waiting for numbers that will never arrive, and leaves thread
replies pointing at a parent that no longer exists.

It also quietly rewrites a shared record: a room is a conversation several people took part in,
and removing one person's turns changes what the others said in reply.

## Decision

Both paths **redact in place**:

- body cleared, status set to a tombstone;
- edit history, reactions, and attachment blobs destroyed;
- the row, its `commit_seq`, and its thread links retained.

Erasure additionally pseudonymises the account (`deleted-user-<pk>`), deactivates it, and clears
name, email, and password.

## Consequences

- Sequence integrity survives retention and erasure; `verify_integrity` still passes afterwards.
- A tombstone discloses that *something* was said at that position, and by whose pseudonym. For
  the retention case that is the intended record. For erasure it is the residue we accept in
  exchange for not corrupting other participants' history — and it is stated plainly in the
  privacy policy rather than glossed over.
- `erase_user --purge-messages` exists for obligations that require the content itself to be
  irrecoverable. It still keeps the tombstones.
- Audit events are exempt from retention. An audit trail that expires is not an audit trail; its
  actor labels are snapshots taken at write time, which is what makes it evidence.
