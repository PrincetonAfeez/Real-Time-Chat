# ADR-0006: Feature flags are environment booleans, not a rollout system

## Context

An incident needs a lever faster than a deploy. Rolling back an image takes minutes and reverts
everything, including the fix that was fine.

The tempting answer is a flag service: per-tenant targeting, percentage rollouts, a UI. That is a
product in itself, with its own storage, caching, and failure modes — and its own ability to take
the site down when the flag store is unreachable.

## Decision

A flag is a boolean read from settings, and therefore from the environment:

```python
FEATURE_FLAGS = {"attachments": env_bool("FEATURE_ATTACHMENTS", True), ...}
```

`operations.flags.require(name)` raises `PermissionDenied` at the entrance of a gated surface;
`enabled(name)` is used where a softer path exists. Flags gate attachments, threads, search, the
public API, and invitations — the surfaces most likely to need switching off in a hurry.

There is no per-tenant targeting and no percentage rollout, and the module says so.

## Consequences

- Turning a surface off is a config change plus a worker restart: seconds, no build.
- The flag store is the process environment, so there is nothing extra to be unreachable.
- Flags are global. A problem affecting one workspace can only be answered by turning the surface
  off for everyone, or by suspending that workspace. That is the honest cost of the simple
  design, and it is the first thing to revisit if a real gradual-rollout need appears.
- Gated surfaces fail closed: with the flag off, the API returns 503 and the UI returns 403,
  rather than half-working.
