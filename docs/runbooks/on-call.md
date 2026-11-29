# On-call and escalation

## Rotation

A weekly rotation, handed over at a fixed time. The roster and contact details live in the
paging tool, not in this repository - a repo is the wrong place for phone numbers.

| Tier | Who | Reached by | Expected acknowledgement |
| --- | --- | --- | --- |
| Primary | on-call engineer | paging tool | 15 minutes, 24/7 for SEV1 |
| Secondary | second engineer | paging tool, auto-escalates after 15 min unacknowledged | 30 minutes |
| Escalation | engineering lead | phone | 1 hour |

If the rotation has exactly one person - which is a legitimate state for a small product - say so
plainly to customers rather than implying 24/7 cover that does not exist. That is the
`accepted_limitations` line, not a finding.

## What pages

Only the alerts marked **page** in [`observability.md`](observability.md). Everything else goes
to a queue that is triaged next business day. An on-call rotation that pages on non-actionable
alerts stops being answered, which is worse than having no rotation.

## Handover checklist

At the end of a shift, the outgoing engineer writes:

1. Any incident that is still open, with current state and the next step.
2. Any alert that fired and was silenced, and when the silence expires.
3. Any deploy still being watched.
4. Anything deferred to the next shift.

## On-call toolkit

```bash
# Is it up, from outside?
curl -sS https://<host>/readyz

# What is the process doing?
kubectl logs -l app=pulseroom --since=15m | jq 'select(.level=="ERROR")'

# Follow one request end to end.
kubectl logs -l app=pulseroom --since=1h | jq 'select(.request_id=="<id>")'

# Are the room invariants intact?
python manage.py verify_integrity

# Turn a surface off without deploying.
FEATURE_ATTACHMENTS=0   # then restart workers, or set it in the platform's config
```
