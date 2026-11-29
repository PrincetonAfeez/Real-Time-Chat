# Incident response

## Severity

| Level | Definition | Response |
| --- | --- | --- |
| **SEV1** | Customer data exposed, lost, or corrupted; or the product is unusable for everyone. | Page immediately, all hands, customer comms within 1 hour. |
| **SEV2** | A core workflow is broken for a subset of customers (sending, receiving, sign-in). | Page during business hours, respond within 1 hour. |
| **SEV3** | Degraded but usable: fan-out lag, a secondary feature down, elevated errors. | Next business day. |

Cross-workspace data access is **always SEV1**, even for one record, even if unread.

## Roles

- **Incident commander** - runs the incident, makes the call, is not also debugging.
- **Operator** - executes changes; the only person touching production during the incident.
- **Comms** - writes updates to customers and internal channels.

For a single-operator deployment one person holds all three; the point of naming them is that
each responsibility is consciously discharged, not that three people exist.

## First fifteen minutes

1. **Declare.** State severity in the incident channel. Silence is not a decision.
2. **Stop the bleeding before diagnosing.** In order of preference:
   - flip the relevant `FEATURE_*` flag off (no deploy, seconds);
   - roll back to the previous image ([`deployment.md`](deployment.md));
   - scale the affected worker to zero if it is actively causing harm.
3. **Capture evidence** before restarting anything: the `request_id` of a failing request, the
   error log excerpt, `/readyz` output, and the current image tag.
4. **Post an update** even if the update is "investigating, no cause yet".

## Data exposure

If cross-workspace or cross-room access is suspected:

1. Suspend the implicated API tokens (workspace admin → Revoke) and, if an account is involved,
   suspend the workspace membership.
2. Query `AuditEvent` for the actor and window. The trail is append-only and cannot be edited
   from the admin, so it is admissible as the record of what happened.
3. Scope the blast radius before communicating: which workspaces, which rows, which window.
4. Notify affected customers. Under GDPR a personal-data breach is notifiable to the supervisory
   authority within 72 hours of becoming aware.

## Communication

- Internal: incident channel, updates at least every 30 minutes while SEV1/SEV2 is open.
- External: status page or direct email to workspace owners. Say what is broken, what customers
  should expect, and when the next update lands. Do not promise a fix time you do not have.

## After

Write a postmortem within five working days: timeline, contributing causes, what detected it,
what the detection *should* have been, and the concrete follow-up items with owners. Blameless -
the useful question is why the system allowed the mistake, not who typed it.

Every SEV1 and SEV2 gets a postmortem. SEV3 gets one if it recurs.
