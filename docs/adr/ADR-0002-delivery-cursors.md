# ADR-0002: Server-Authoritative Delivery Cursors

## Decision

Reconnect replay starts from the server-recorded delivery cursor. A browser-supplied cursor can only widen replay by moving the lower bound backward; it cannot move the lower bound forward.

## Consequences

- A malicious or buggy client claiming a future message cannot skip durable history.
- Delivery, read state, and message mutation watermarks are separate.
- Reconnect returns messages above `last_delivered_seq` and changed messages above `last_state_seq`.
