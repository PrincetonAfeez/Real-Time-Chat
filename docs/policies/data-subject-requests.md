# Data subject requests

Requests arrive at `SUPPORT_EMAIL`. Both procedures are operator-run rather than self-service:
identity verification is the hard part of a DSAR, and a self-service button that skips it is a
data-exposure feature wearing a compliance costume.

## Verify first

1. Confirm the requester controls the account: reply to the address on the account, or have a
   workspace owner confirm.
2. Record who verified, how, and when. That record is the defence if the request was fraudulent.
3. Only then run the command.

Statutory clock: **30 days** under GDPR (extendable by two months for complex requests, with
notice). Log the received date.

## Access request (Article 15) - export

```bash
python manage.py export_user_data <username> --output dsar-<username>.json
```

Returns JSON containing the account fields, workspace and room memberships, every message the
person sent (redacted ones stay redacted), message edits they authored, reactions, attachment
metadata, notifications, API token metadata (name/prefix/scope — never the secret), MFA enrollment
state (never secrets or recovery codes), audit events they acted in (capped), and read state.

Deliver over an authenticated channel. Do not email it as a plain attachment.

**What the export does not include:** password hashes; API token secrets; MFA TOTP secrets and
recovery codes; session keys; other people's messages that merely mention the requester. Those are
another person's content in a shared record; disclosing them would expose a third party. If the
request specifically concerns mentions, extract them under review rather than by script.

## Tenant (workspace) deletion

When an organisation must retire an entire workspace tenant (not a single user):

```bash
python manage.py soft_delete_workspace <workspace-slug> --actor <owner-or-staff-username>
```

This sets `Workspace.status=deleted`, marks rooms deleted, revokes open invitations and API
tokens, and suspends memberships. Message history and audit events are retained (tombstone, not
hard delete). Access checks treat a deleted workspace like an inactive one — members lose
visibility immediately on the next authorization read.

## Erasure request (Article 17)

```bash
python manage.py erase_user <username> --yes
# add --purge-messages when the content itself must go
python manage.py erase_user <username> --yes --purge-messages
# sole workspace/room owners require a successor
python manage.py erase_user <username> --yes --successor <other-username>
```

Erasure:

- refuses when the subject is the sole active workspace or room owner unless `--successor`
  transfers ownership first;
- deactivates the account, clears name and email, and sets an unusable password;
- renames the account to a stable pseudonym `deleted-user-<pk>`;
- revokes all API tokens they own and deletes MFA devices/recovery codes;
- suspends every workspace membership and deletes room memberships;
- destroys every attachment the person uploaded, blob and row;
- deletes their reactions, notifications, delivery cursors, and read positions;
- clears them as the *actor* on notifications raised for other people;
- always deletes `MessageEdit` history for messages they sent or edits they authored
  (so default erasure is not identity-only for edit plaintext);
- with `--purge-messages`, also blanks their message bodies and marks them deleted.

It deliberately does **not** delete message rows. A room is a shared record: removing rows would
break the sequence every other participant's client relies on, and would silently alter a
conversation other people took part in. Default erasure removes identity and edit history; live
message bodies remain unless `--purge-messages` tombstones them (with realtime reconciliation).

An `AuditEvent` records the erasure, with counts and without the erased identity.

## Rectification (Article 16)

Account fields (username, email) are editable in the Django admin. Message content is not
rectified by an operator - the author can edit their own message inside the edit window, and an
edit records the previous body in `MessageEdit`. If a message must be corrected after the window,
the honest path is moderation (which tombstones it) plus a new message, not silent rewriting of
what someone said.

## Restriction and objection (Articles 18, 21)

Suspend the workspace membership (workspace admin → status → Suspended). Access stops at the next
authorization check; open sockets close on the next room-scoped event or fan-out (access TTL 30s).
Data is retained but not processed for delivery.

## Portability (Article 20)

The access export above is machine-readable JSON and serves as the portability response. For a
whole workspace rather than one person, use `export_workspace --include-bodies`.

## Record of requests

| Received | Type | Subject | Verified by | Completed | Notes |
| --- | --- | --- | --- | --- | --- |
| _(no requests received)_ | | | | | |
