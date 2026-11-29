# Compliance control mapping

## Scope honesty

**PulseRoom is not certified against anything.** There is no SOC 2 report, no ISO 27001
certificate, no HIPAA BAA, and no independent penetration test. Nothing in the product, the
README, or the UI claims otherwise.

What follows maps controls a compliance programme would ask about to the mechanisms that exist in
this codebase. It is evidence a deploying organisation can build on - not a claim of compliance,
and it is not a substitute for an audit.

## GDPR

| Article | Requirement | Mechanism | Status |
| --- | --- | --- | --- |
| 5(1)(c) | Data minimisation | Message bodies never logged; errors reported without PII; export excludes third-party content | implemented |
| 5(1)(e) | Storage limitation | Per-workspace retention window enforced daily by `apply_retention` | implemented |
| 15 | Right of access | `export_user_data` | implemented |
| 16 | Rectification | Admin for account fields; author edit window for content | implemented |
| 17 | Erasure | `erase_user`, optionally `--purge-messages` | implemented |
| 18 | Restriction | Suspend workspace membership | implemented |
| 20 | Portability | `export_user_data` (JSON), `export_workspace` | implemented |
| 25 | Data protection by design | Authorization resolved centrally; autoescaping by default; secrets hashed | implemented |
| 28 | Processor obligations | [`subprocessors.md`](subprocessors.md) register + vendor process | process documented; populate per deployment |
| 30 | Records of processing | [`data-retention.md`](data-retention.md) inventory | implemented |
| 32 | Security of processing | [`security.md`](security.md); TLS, hashing, MFA (staff required in production), access control, immutable audit trail | implemented |
| 33/34 | Breach notification | [`../runbooks/incident-response.md`](../runbooks/incident-response.md), 72-hour clock stated | procedure documented |
| 35 | DPIA | [`dpia.md`](dpia.md) §8.1 product assessment signed; §8.2 controller adoption at go-live | product signed; controller adoption is a deploy checklist item |

## SOC 2 (Trust Services Criteria)

| Criterion | Control | Evidence |
| --- | --- | --- |
| CC6.1 Logical access | Role-based authorization at workspace and room level; TOTP MFA (staff required when `DEBUG=0`) | `rooms/policies.py`, `operations/auth_views.py`, `operations/middleware.py`, `operations/test_mfa.py`, `operations/test_mfa_policy.py` |
| CC6.6 Boundary protection | Origin-validated WebSockets, HSTS, secure cookies, CSRF, CSP | `config/settings.py`, `config/asgi.py`, `operations/middleware.py` |
| CC6.7 Credential handling | PBKDF2 hashes; login throttling; API tokens and invites stored as SHA-256, shown once | `operations/models.py`, `operations/auth_views.py`, `workspaces/models.py` |
| CC6.8 Malicious input | Extension allow-list, size caps, sanitised filenames, no inline scripts | `messages/attachments.py` |
| CC7.1 Detection | Structured logs with request correlation, alerting thresholds | [`../runbooks/observability.md`](../runbooks/observability.md) |
| CC7.2 Monitoring | External `/readyz` check paging a human | same |
| CC7.3/7.4 Incident response | Severity ladder, roles, comms, postmortem | [`../runbooks/incident-response.md`](../runbooks/incident-response.md) |
| CC7.5 Recovery | Backup + CI-verified, timed restore drill; DR targets | [`../runbooks/backup-restore.md`](../runbooks/backup-restore.md), [`../runbooks/disaster-recovery.md`](../runbooks/disaster-recovery.md) |
| CC8.1 Change management | CI gates on every merge; `pip-audit` + `bandit`; expand/contract migrations; image rollback | `.github/workflows/ci.yml`, [`../runbooks/deployment.md`](../runbooks/deployment.md) |
| A1.1 Capacity | Constant-query hot-path guards enforced in CI; wall-clock probe | `operations/test_capacity.py`, [`../runbooks/load-testing.md`](../runbooks/load-testing.md) |
| C1.1 Confidentiality | Tenant isolation via workspace-scoped querysets, dedicated cross-tenant test suite | [`security.md`](security.md), `operations/test_isolation.py` |
| PI1.1 Processing integrity | Gap-free `commit_seq`, idempotent sends, daily `verify_integrity` | `messages/services.py` |
| CC7.1 Vulnerability mgmt | Automated dependency + static scanning in CI; disclosure policy | `.github/workflows/ci.yml`, [`../../SECURITY.md`](../../SECURITY.md) |

## Gaps a real audit would open

1. **External firm penetration test not commissioned.** An in-house adversarial security review
   with runtime validation is on file ([`security-review.md`](security-review.md)); a third-party
   engagement remains recommended before large-scale public exposure.
2. **Controller DPIA adoption (§8.2) is completed by the deploying organisation at go-live**, not
   in this repository. The product assessment (§8.1) is signed.
3. **Wall-clock fan-out is recorded on a production-shaped compose stack** (see
   [`../runbooks/load-testing.md`](../runbooks/load-testing.md)); a larger dedicated-hardware run
   remains optional for capacity planning.

Closed since earlier passes: audit-log immutability (DB triggers), MFA, CI Postgres restore_drill,
CSP, licence declaration, subprocessor self-hosted register, deployable uptime/alert pack
(`ops/blackbox.yml`, `ops/alertmanager.yml`), and workspace soft-delete (`soft_delete_workspace`).

Each is listed rather than papered over, because a mapping document that hides its gaps is worse
than no mapping document.
