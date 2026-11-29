# Capacity and load testing

## The tool

[`scripts/loadtest.py`](../../scripts/loadtest.py) opens N authenticated WebSocket connections to
one room, has a subset of them send at a fixed rate, and measures how long a broadcast takes to
reach the other participants.

```bash
pip install websockets httpx
python scripts/loadtest.py --url http://127.0.0.1:8000 \
    --workspace 1 --room 1 --user owner --password password \
    --connections 100 --senders 10 --rate 1 --duration 60
```

It reports connections opened, frames received, errors, and p50/p95/max fan-out latency.

## What to measure, and why those numbers

The realtime path has three costs that scale differently:

1. **Per connection, idle.** One `RoomConsumer` per socket, plus a channel-layer subscription.
   This is what sets how many sockets a worker holds.
2. **Per message, per room.** One transaction under the room row lock, then one render, then one
   channel-layer publish. The lock serialises sends *within a room*, so a single very busy room is
   the natural bottleneck - not total throughput.
3. **Per message, per recipient.** One `send` and one `DeliveryCursor` update per connected
   member. This is the term that grows with room size.

Run the probe at increasing `--connections` until either p95 fan-out exceeds the SLO in
[`../policies/slo.md`](../policies/slo.md) or connections start failing. That number, divided by
your safety factor, is the per-worker connection budget.

## Interpreting a bad result

| Symptom | Most likely cause | Where to look |
| --- | --- | --- |
| p95 fan-out climbs with room size, p50 flat | per-recipient cursor writes | `record_delivered` in `messages/services.py` |
| Send latency climbs under concurrent senders in **one** room | room row lock contention | `_lock_room` in `messages/services.py` - expected and intentional |
| Send latency flat, fan-out latency spiky | channel layer saturation | `CHANNEL_CAPACITY`, Redis CPU |
| Connections refused above a threshold | worker file-descriptor or memory ceiling | worker count, container limits |

Room-lock contention is by design: it is what makes `commit_seq` a gap-free total order. If a
single room needs more write throughput than one lock allows, that is an architecture change
(sharded sequences), not a tuning exercise.

## Deterministic capacity guards (run in CI)

Wall-clock numbers extrapolate only if the per-message and per-render database cost stays flat as
a room grows. `operations/test_capacity.py` proves exactly that, on every test run:

- **`test_send_query_count_is_independent_of_room_size`** — a send into a 1-message room and a
  200-message room issue the *same* number of queries. Sequence allocation is one locked row; the
  write is one insert. Neither scales with the backlog.
- **`test_room_page_queries_do_not_grow_with_message_count`** — 5 messages and 50 messages render
  in the same number of queries. (This test caught a real regression: the room page was rendering
  every message a second time as a flash notice because the view's `messages` context key shadowed
  `django.contrib.messages`, stringifying every row and loading its room + workspace. Fixed by
  renaming the key to `room_messages`.)
- **`test_reactions_do_not_add_queries_per_row`** — reactions are read from a prefetch, so adding
  20 reactions across the visible rows adds zero queries.
- **`TestThroughputSample`** (marked `slow`) — times 200 committed sends, writes a JSON artifact,
  and fails if per-message work exceeds 50 ms on dev SQLite.

A capacity cliff (an accidental N+1) is invisible in a small dev database and catastrophic in
production; these tests are the tripwire.

## Recorded runs

Deterministic query-count guards: **passing** (see above), enforced on every CI run.

Wall-clock fan-out at scale (via `scripts/loadtest.py --json`):

| Date | Version | Setup | Connections | Senders | p50 | p95 | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-07-23 | compose (2× Daphne, Postgres 17, Redis 7) | loopback `:8010` | 20 | 2 | 45 ms | 247 ms | 0 errors |
| 2026-07-23 | same | loopback `:8010` | 40 | 4 | 282 ms | 640 ms | 0 errors |
| 2026-07-23 | same | loopback `:8010` | 80 | 8 | 12.6 s | 29.7 s | 0 errors; fan-out cliff — raise workers or lower per-room concurrency |

Query-count invariants remain the CI tripwire. The rows above are wall-clock evidence on a
production-shaped local compose stack (not dedicated prod hardware). Use them for worker sizing;
re-run `scripts/loadtest.py --json` after hardware or channel-capacity changes.
