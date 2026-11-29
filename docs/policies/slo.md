# Service level objectives

Internal engineering targets. They are **not** a contractual SLA; nothing in this repository
implements SLA credit machinery, and the terms template says so.

## Objectives

| Service | Indicator | Objective | Window |
| --- | --- | --- | --- |
| Room page | server-side latency, p95 | < 400 ms | 28 days |
| Room page | availability (non-5xx) | 99.9% | 28 days |
| Message send | commit-to-broadcast, p95 | < 250 ms | 28 days |
| Message send | success rate | 99.95% | 28 days |
| WebSocket connect | time to first frame, p95 | < 1 s | 28 days |
| Integration API | latency, p95 | < 500 ms | 28 days |
| Probes | `/readyz` success from outside | 99.9% | 28 days |

## Error budget

99.9% over 28 days is roughly **40 minutes** of unavailability. Policy:

- **Budget > 50% remaining:** ship normally.
- **Budget < 50%:** no non-essential deploys on Fridays; reliability work is prioritised.
- **Budget exhausted:** feature work stops until the budget recovers or the cause is fixed.

## What is deliberately excluded

- **Fan-out delivery is not covered by an availability objective.** Broadcast is best-effort by
  design: a message is durable at commit, and a client that misses a broadcast recovers it on
  reconnect via the delivery cursor. Measuring broadcast as an availability target would
  mis-state the guarantee the system actually makes.
- **Presence and typing indicators have no objective.** They are ephemeral cache state and are
  expected to be wrong immediately after a worker restart.

## Delivery semantics (the guarantee behind the numbers)

- **Durability:** a message is durable once `send_message` commits. The API returns 201 only
  after commit.
- **Ordering:** total order per room, by a gap-free `commit_seq` allocated under the room lock.
- **Delivery:** **at-least-once** to each session. A reconnecting client replays from its
  server-side cursor and may receive a fragment it already rendered; the client de-duplicates by
  message id and keeps the copy with the highest `room_state_seq`.
- **Idempotency:** every send carries a `client_message_id`, unique per (room, sender). A retry
  after an ambiguous failure produces the same message, not a second one.

## Measurement

Latency and availability come from the JSON log stream (`request_id`-correlated, see
[`../runbooks/observability.md`](../runbooks/observability.md)) and the external `/readyz`
check. Capacity numbers come from [`../runbooks/load-testing.md`](../runbooks/load-testing.md).

Objectives above are **targets, not measurements**. Until the recorded-runs table in the load
testing runbook has rows and the log pipeline has 28 days of history, treat them as the
commitment being worked toward.
