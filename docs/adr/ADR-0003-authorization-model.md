# ADR-0003: One authorization resolver, not per-call-site checks

## Context

Authorization is asked the same question from four places — HTTP views, the WebSocket consumer,
the message services, and the integration API. The first version resolved membership inside each
predicate, so `can_send_message` re-queried what `can_view_room` had just read, and a single send
executed the same two membership queries four or five times.

Worse than the cost: each call site could reach a *different* answer, because each one decided
independently which queries to run.

## Decision

Every decision resolves through `rooms.policies.access_for(user, room)`, which reads the
workspace membership and the room membership in one pass and returns an immutable `RoomAccess`.
The predicates (`can_view_room`, `can_send_message`, `can_moderate_room`) are pure functions of
that value and accept a pre-resolved `access` argument.

Call sites that need several answers about the same pair resolve once and pass it down.

## Consequences

- One place to read, and to change, when a rule changes.
- A send resolves membership once instead of per predicate.
- `RoomAccess` is a snapshot. The WebSocket consumer re-resolves it at most every 30 seconds
  (`ACCESS_TTL_SECONDS`) on room-scoped inbound events and fan-out handlers, which bounds how
  long a revoked member keeps receiving fragments. That window is a deliberate trade against a
  database read per broadcast per socket.
- Mutes are enforced in the resolver rather than at call sites, so a muted workspace admin is
  muted everywhere — including paths that only ever asked "is this person an admin".
