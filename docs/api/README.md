# Integration API

A small read/write JSON API for bots and integrations. It is intentionally three endpoints: the
authorization path is the *same* policy code the UI uses, and every endpoint added is another
place that could drift from it.

Machine-readable contract: [`openapi.yaml`](openapi.yaml).

## Versioning and deprecation

- The path carries the major version: `/api/v1/…`. Breaking changes ship as `/api/v2/…`.
- Every response carries `X-PulseRoom-API-Version` with the dated contract version
  (currently `2026-07-01`). Additive changes bump this date; they never break a caller.
- **Deprecation policy:** a version is supported for at least 12 months after its successor
  ships. When a version is deprecated, responses will carry `Deprecation` and `Sunset` headers
  (not yet emitted — no deprecated major exists). Customers with active tokens on a deprecated
  version are notified before the sunset date.
- Breaking changes are never made inside a major version. If it would break a caller, it is a
  new version.

## Authentication

```
Authorization: Bearer prk_<token>
```

Tokens are created in **Workspace admin → API tokens**. The plaintext is shown once, in the
response that creates it; only a SHA-256 hash is stored.

Two scopes:

| Scope | Allows |
| --- | --- |
| `read` | `GET /rooms/`, `GET /rooms/{id}/messages/` |
| `write` | everything in `read`, plus `POST /rooms/{id}/send/` |

A token is workspace-scoped. It can never reach a room outside the workspace it was issued for,
even if its owner belongs to several. It also inherits its owner's standing: suspend the owner's
workspace membership and the token stops working immediately.

## Rate limits

`API_RATE_LIMIT_PER_MINUTE` (default 120) per token. Over the limit:

```
HTTP/1.1 429 Too Many Requests
Retry-After: 60
X-RateLimit-Limit: 120
```

## Errors

```json
{"error": {"code": "invalid", "message": "since_seq must be an integer."}}
```

| Status | `code` | Meaning |
| --- | --- | --- |
| 400 | `invalid` | malformed body or query parameter |
| 401 | `unauthorized` | missing, unknown, revoked, or expired token |
| 403 | `forbidden` | token scope too low, or the owner may not act in that room |
| 404 | `not_found` | room does not exist, or is not visible to this token |
| 405 | — | wrong method |
| 413 | `too_large` | request body over 64 KB |
| 429 | `rate_limited` | see `Retry-After` |
| 503 | `unavailable` | the API feature flag is off |

Messages are safe to show to a caller: they never contain stack traces, SQL, or internal paths.

## Idempotency

`POST /rooms/{id}/send/` **requires** `client_message_id`, unique per (room, sender). Retrying
after a timeout is safe:

- first accepted call → `201 Created`, `{"created": true}`
- any replay → `200 OK`, `{"created": false}` and the original message

## Pagination

`GET /rooms/{id}/messages/` returns oldest-first, capped by `limit` (default 50, max 200), and
returns `next_since_seq`. Poll forward by passing it back as `since_seq`:

```bash
curl -H "Authorization: Bearer $TOKEN" \
  "https://chat.example.com/api/v1/rooms/1/messages/?since_seq=42&limit=100"
```

## Worked example

```bash
TOKEN=prk_...

# What can this token see?
curl -H "Authorization: Bearer $TOKEN" https://chat.example.com/api/v1/rooms/

# Post, idempotently.
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"body":"Deploy 1.4.2 finished","client_message_id":"deploy-1.4.2"}' \
  https://chat.example.com/api/v1/rooms/1/send/

# Reply into a thread.
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"body":"…and the smoke tests passed","parent_id":123,"client_message_id":"deploy-1.4.2-ok"}' \
  https://chat.example.com/api/v1/rooms/1/send/
```

## Not in the API

Attachments, reactions, pins, moderation, presence, and workspace administration are UI and
WebSocket surfaces only. They are not undocumented - they are deliberately not exposed.
