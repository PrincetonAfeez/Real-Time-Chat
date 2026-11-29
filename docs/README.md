# PulseRoom documentation

| Area | Document |
| --- | --- |
| Architecture decisions | [`adr/`](adr/) |
| Running it locally | [`runbooks/local-development.md`](runbooks/local-development.md) |
| Deploying and rolling back | [`runbooks/deployment.md`](runbooks/deployment.md) |
| Backups and restores | [`runbooks/backup-restore.md`](runbooks/backup-restore.md) |
| Disaster recovery (RTO/RPO) | [`runbooks/disaster-recovery.md`](runbooks/disaster-recovery.md) |
| Monitoring and alerting | [`runbooks/observability.md`](runbooks/observability.md), [`../ops/prometheus-alerts.yml`](../ops/prometheus-alerts.yml) |
| Scheduled jobs, caching, shutdown | [`runbooks/scheduled-jobs.md`](runbooks/scheduled-jobs.md) |
| Incidents and escalation | [`runbooks/incident-response.md`](runbooks/incident-response.md) |
| On-call rotation | [`runbooks/on-call.md`](runbooks/on-call.md) |
| Capacity and load testing | [`runbooks/load-testing.md`](runbooks/load-testing.md) |
| Service level objectives | [`policies/slo.md`](policies/slo.md) |
| Security posture | [`policies/security.md`](policies/security.md) |
| Data retention and residency | [`policies/data-retention.md`](policies/data-retention.md) |
| Data subject requests | [`policies/data-subject-requests.md`](policies/data-subject-requests.md) |
| Data protection impact assessment | [`policies/dpia.md`](policies/dpia.md) |
| Subprocessors and vendor management | [`policies/subprocessors.md`](policies/subprocessors.md) |
| Compliance control mapping | [`policies/compliance-mapping.md`](policies/compliance-mapping.md) |
| Security review evidence | [`policies/security-review.md`](policies/security-review.md) |
| SaaS audit reports | [`audits/`](audits/) |
| Vulnerability disclosure | [`../SECURITY.md`](../SECURITY.md) |
| Integration API | [`api/README.md`](api/README.md) |

## What this product does not attempt

These are deliberate boundaries, not a backlog:

- **No self-service signup.** Accounts arrive by workspace invitation; there is no public
  registration form and no self-service password reset. Password changes are authenticated
  (`/accounts/password_change/`); resets are an operator action.
- **No SSO/SAML/SCIM.** Identity is Django's own user model, with TOTP two-factor authentication
  (`/accounts/2fa/`). Staff MFA is required whenever `DEBUG=0` (`REQUIRE_MFA_FOR_STAFF`); set
  `REQUIRE_MFA=1` to require it for every account. An external IdP is not present.
- **No email delivery.** There is no mail backend. Invitations produce a link that is shown once
  to the administrator who created it, to be delivered out of band.
- **Single region.** There is no multi-region topology, no data residency selector, and no CDN
  configuration in this repository.
- **No mobile application.** The UI is a responsive server-rendered web app.
- **English only.** `USE_I18N` is on, but no translation catalogues are shipped.
- **Malware scanning is operator-wired.** Uploads are type- and size-restricted and served through
  an authorization check. Set `ATTACHMENT_SCAN_COMMAND` (for example ClamAV) to reject infected
  files; with it unset, content scanning is not performed.
