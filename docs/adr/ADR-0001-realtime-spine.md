# ADR-0001: ASGI, Channels, and HTML over WebSocket

## Decision

PulseRoom serves HTTP and WebSocket traffic through ASGI with Django Channels. The browser uses HTMX's WebSocket extension and receives Django-rendered HTML fragments.

## Consequences

- Django templates remain the rendering boundary, so autoescaping protects user content by default.
- Redis is a live fanout layer in production, while PostgreSQL remains the source of durable message truth.
- Consumers stay thin and delegate validation, transactions, idempotency, and cursor updates to services.
