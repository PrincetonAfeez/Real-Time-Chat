# Security review evidence

**Date:** 2026-07-23  
**Scope:** Full application tree (initial import vs empty base) plus live compose stack  
**Method:** Adversarial code review (authz, WebSocket session, tenant isolation, secret
handling, privilege escalation) and runtime probes (`scripts/runtime_security_probe.py`,
cross-worker session check, unauthenticated API/WS rejection).

This document satisfies the ENTERPRISE control “penetration test **or** security review
evidence.” It is an in-house human review with runtime validation, not a third-party firm
engagement. An external pen-test remains advisable before large-scale public exposure.

## Findings and disposition

| Severity | Finding | Disposition |
| --- | --- | --- |
| High | Compose migrate always seeded known superuser credentials; web ports bound on all interfaces | **Fixed** — `SEED_DEMO` opt-in (default off), compose seed uses `--no-superuser`, loopback-only ports (`127.0.0.1:8010/8011`) |
| Medium | Revoked members may receive live fragments for up to `ACCESS_TTL_SECONDS` (30s) | **Accepted design** — documented in ADR-0003; mutating paths re-check immediately; fan-out bounded by TTL |

## Areas reviewed with no medium+ finding

- Cross-tenant isolation (HTTP, API, WebSocket, search, attachments) — `operations/test_isolation.py`
- API bearer scoping and rate limits
- WebSocket connect auth + origin validation
- Session/MFA challenge handling; X-Forwarded-* only when `BEHIND_TLS_PROXY=1`
- Attachment allow-list, sanitized names, auth-checked download
- XSS via autoescaped templates over the WS HTML path
- Secrets not committed (`.env` gitignored)

## Runtime validation (compose, 2026-07-23)

- `/livez` and `/readyz` 200 on both workers; `/readyz` omits the `debug` field when `DEBUG=0`
- Unauthenticated home → login redirect; API without/bogus token → 401
- CSP, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`
- Reader mute → 403; missing room → 404; unauthenticated WS rejected
- Session shared across workers on Redis-backed DB sessions
- `manage.py check --deploy` clean under production-shaped SSL/HSTS env
- Soft-delete / seed hardening verified after remediation

## References

- [`security.md`](security.md)
- [`../../SECURITY.md`](../../SECURITY.md)
- [`../adr/ADR-0003-authorization-model.md`](../adr/ADR-0003-authorization-model.md)
- [`../../scripts/runtime_security_probe.py`](../../scripts/runtime_security_probe.py)
