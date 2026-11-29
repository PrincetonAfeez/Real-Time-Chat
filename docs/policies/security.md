# Security posture

## Exposed surfaces

| Surface | Authentication | Authorization |
| --- | --- | --- |
| `/accounts/login/` | none (it is the front door) | throttled per username and per IP |
| Web UI (`/`, `/rooms/…`, `/search/`, `/inbox/`) | session cookie | `rooms.policies` on every request |
| `/workspace/…` admin | session cookie | workspace owner/admin only |
| WebSocket `/ws/workspaces/…/rooms/…/` | session cookie, origin-validated | authorized on connect; room-scoped inbound/outbound re-checked every 30s |
| `/api/v1/…` | `Authorization: Bearer prk_…` | workspace-scoped token + the same room policy |
| `/attachments/<id>/` | session cookie | room membership of the file's room |
| `/accounts/2fa/…` | session cookie | manages the acting user's own authenticator only |
| `/livez`, `/healthz`, `/readyz` | none | no customer data in the response |
| `/legal/…`, `/.well-known/security.txt` | none | static documents |

## Authentication

- Passwords are hashed with Django's default **PBKDF2-SHA256** with a per-user salt, through
  `django.contrib.auth`. Validators enforce minimum length, non-numeric, not-common, and
  dissimilar-to-user-attributes.
- Sessions are server-side (database-backed), `HttpOnly`, `SameSite=Lax`, `Secure` in production,
  with a 14-day default lifetime. Django cycles the session key on login, so a pre-login session
  identifier cannot be fixated.
- **Revocation:** deleting the `django_session` row ends that session immediately. Suspending a
  `WorkspaceMembership` removes access at the next authorization check - within one request for
  HTTP; for WebSockets, the next room-scoped event or fan-out (bounded by a 30-second access TTL)
  closes the socket.
- **Brute force:** `operations/auth_views.py` throttles by username *and* by source address
  before credentials are checked, returning 429 with `Retry-After`. A successful login clears
  the counters.
- **MFA:** TOTP (RFC 6238, stdlib implementation in `operations/mfa.py`) enrolled at
  `/accounts/2fa/`. Staff/superuser enrollment is required when `DEBUG=0`
  (`REQUIRE_MFA_FOR_STAFF`); set `REQUIRE_MFA=1` for every account. Once enrolled, login stops
  at a throttled second-factor challenge before the session is authenticated; single-use recovery
  codes cover a lost authenticator. Disabling it
  requires a current code. It is optional per account, not mandatory - that choice is the
  accepted limitation, not the absence of the feature.
- **There is no password reset flow.** Reset is an operator action. This removes the single most
  commonly abused unauthenticated surface in a product of this size.

## Authorization

Every decision resolves through `rooms/policies.py::access_for`, which reads the workspace
membership and the room membership in one pass and returns an immutable `RoomAccess`. Nothing
authorizes off a request parameter or a client-supplied flag.

The UI hides affordances the user cannot use, but **the server re-checks every one of them** -
the message row fragment is broadcast identically to every member of a room, so client-side
gating is presentation only and is treated as such.

## Tenant isolation

A workspace is the tenant boundary.

- Room listings derive from `rooms/selectors.py::visible_rooms_queryset`, which starts from the
  user's *active* workspace memberships. There is no code path that lists rooms without it.
- Search is scoped through the same queryset, so a query can never surface a message from a
  workspace the searcher is not in.
- API tokens are workspace-scoped: a token cannot read outside its own workspace even if its
  owner belongs to several.
- Attachments inherit their room's authorization; an unauthorized fetch returns 404, not 403, so
  the existence of a file is not disclosed.
- A private room returns the same 403 to a workspace member who is not in it as it would for a
  room that does not exist - membership of a private room is itself private.

Cross-tenant access is covered by tests (`rooms/tests.py`, `messages/tests.py`,
`operations/tests.py`); the API-scoping and attachment cases are asserted explicitly.

## Input handling

- All rendering goes through Django templates with autoescaping on. There is no `|safe`, no
  `mark_safe`, and no client-side HTML construction from server data.
- WebSocket frames are size-capped, JSON-parsed defensively, and rate-limited per connection.
  No malformed frame can terminate a socket.
- Uploads are restricted by extension allow-list (no SVG, nothing executable), size-capped, and
  the served `Content-Type` is derived from the extension - never from the browser's claim.
  Everything that is not an image is served `Content-Disposition: attachment` with
  `X-Content-Type-Options: nosniff` and a sandboxing CSP header.
- Filenames are stripped to their basename and sanitised, so path traversal cannot escape
  `MEDIA_ROOT`.
- Redirect targets from form input are validated with `url_has_allowed_host_and_scheme`.

## Transport and browser controls

Enabled when `DEBUG=0`: HSTS (1 year, includeSubDomains, preload), SSL redirect, secure cookies.
Always on: `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: same-origin`, and
`Cross-Origin-Opener-Policy: same-origin`. WebSocket connections are origin-validated against
`ALLOWED_HOSTS`.

**Content-Security-Policy** is sent on every HTML response:

```
default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;
font-src 'self'; connect-src 'self' ws: wss:; form-action 'self';
frame-ancestors 'none'; base-uri 'none'; object-src 'none'
```

No `unsafe-inline` and no `unsafe-eval` are needed: htmx is vendored under `static/vendor/`, the
client lives in `static/js/app.js`, and no template contains an inline script, an inline event
handler, or an inline `style` attribute. Override with `CONTENT_SECURITY_POLICY`, or set
`CSP_REPORT_ONLY=1` while rolling out a change. Attachment downloads carry their own, stricter
sandbox policy.

## Secrets

No production credentials are committed. `SECRET_KEY`, `DATABASE_URL`, and `REDIS_URL` come from
the environment; `.env` is gitignored and `.dockerignore` keeps it out of images. `docker compose`
requires `PULSEROOM_SECRET_KEY` from the host/`.env` (see `.env.example`). Production refuses to
start on the development key, a low-entropy key, or without `DATABASE_URL`. API tokens and
invitations are stored as SHA-256 hashes and the plaintext is rendered exactly once, in the
response that creates it - never persisted to the session store.

## Known gaps

Stated plainly so nobody has to discover them:

1. **MFA for non-staff accounts is optional unless `REQUIRE_MFA=1`.** Staff MFA is required
   whenever `DEBUG=0` unless explicitly overridden.
2. **Malware scanning runs only when `ATTACHMENT_SCAN_COMMAND` is set.**
3. **Login and MFA throttling are per-process when Redis is absent.** With `REDIS_URL` set -
   which production requires - they are cluster-wide.
4. **External firm penetration test not commissioned.** An in-house adversarial security review
   with runtime validation is recorded in [`security-review.md`](security-review.md). Automated
   scanning (`pip-audit`, `bandit`) runs in CI; disclosure policy:
   [`../../SECURITY.md`](../../SECURITY.md).

Audit-log immutability is now enforced by **database triggers** (`operations/migrations/0002`),
not only by application discipline; on SQLite (dev) the DELETE guard is relaxed for test-teardown
compatibility, which is documented in that migration.

## Reporting

Email the address in `SUPPORT_EMAIL`. Reports are acknowledged within two business days.
