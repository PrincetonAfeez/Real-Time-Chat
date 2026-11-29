# Subprocessors and vendor management

## Process

Before adding a vendor that processes personal data:

1. Record legal entity, purpose, data categories, region, and DPA status in the register below.
2. Confirm security posture (SOC 2 / ISO 27001 / DPA in force), and remove entries no longer used.
3. Review the register at least quarterly; log the review in the table at the bottom.

The owner of this process is the [DPO / security owner]. This is a *process*, deliberately, rather
than application code — the register must match the deployment.

## Self-hosted default (this repository)

PulseRoom as shipped processes customer data only in infrastructure **you** operate. There are
**no mandatory third-party subprocessors** in the application code path.

| Subprocessor | Legal entity | Purpose | Data categories | Region | Added | DPA in force |
| --- | --- | --- | --- | --- | --- | --- |
| _(none — self-hosted)_ | — | Application, Postgres, Redis, and media run in the deployer-controlled environment | Account + message content + attachments | Deployer’s region | 2026-07-23 | n/a (controller) |

### Conditional (only if enabled by the deployer)

| Subprocessor | Legal entity | Purpose | Data categories | Region | Added | DPA in force |
| --- | --- | --- | --- | --- | --- | --- |
| Sentry (optional) | Functional Software, Inc. | Error tracking when `SENTRY_DSN` is set (`send_default_pii=False`) | Exception stacks, request path metadata — no intentional PII | Per Sentry project config | enablement date | Required before enablement |

Hosting providers (AWS, GCP, Azure, etc.), CDNs, and log aggregators chosen by the deployer must
be added to the customer-facing register for that deployment.

## Customer-facing register

*Populate for your deployment. One row per external entity that processes personal data.*

| Subprocessor | Legal entity | Purpose | Data categories | Region | Added | DPA in force |
| --- | --- | --- | --- | --- | --- | --- |
| _(start from self-hosted default above)_ | | | | | | |

## Quarterly review log

| Review date | Reviewer | Changes | Next due |
| --- | --- | --- | --- |
| 2026-07-23 | Engineering (repo baseline) | Documented self-hosted default; optional Sentry row | 2026-10-23 |
