# Observability runbook

## Logs

Every log line is JSON when `LOG_JSON=1` (the default outside `DEBUG`) and carries a
`request_id` correlating it to one HTTP request. `operations.middleware.RequestIDMiddleware`
accepts an inbound `X-Request-ID`, truncates it to 64 ASCII characters, and echoes it on the
response, so a trace survives a proxy hop.

Named loggers:

| Logger | What it reports |
| --- | --- |
| `pulseroom.messages` | message commits, edits, tombstones, broadcast failures |
| `pulseroom.realtime` | socket connect/disconnect, rate-limit breaches, unhandled frame errors |
| `pulseroom.auth` | throttled sign-in attempts |
| `pulseroom.rooms` | room creation and state changes |
| `pulseroom.api` | integration API activity |
| `pulseroom.audit` | failures to *write* an audit event (the events themselves are rows) |
| `pulseroom.operations` | readiness check failures |
| `pulseroom.attachments` | upload acceptance |

Message bodies are never logged. Audit events carry identifiers and labels, not content.

## Error tracking

Set `SENTRY_DSN` to ship exceptions to Sentry; `send_default_pii=False` is hard-coded so
customer identifiers do not leave the box. Without a DSN, exceptions still reach the JSON log
stream with a full traceback and a `request_id` - that stream is the queryable error surface,
and whichever log aggregator is in use must alert on `level=ERROR`.

## Probes and uptime monitoring

| Endpoint | Meaning | Monitor as |
| --- | --- | --- |
| `/livez` | process is up | container restart probe, 10s interval |
| `/readyz` | database + cache + channel layer reachable | load-balancer readiness, 15s interval |
| `/readyz` | same, from outside the network | external uptime check, 60s interval, alerts a human |

The external check is the one that pages. An internal-only probe cannot tell you the product is
unreachable to customers.

### Deployable pack (in this repo)

| Artifact | Role |
| --- | --- |
| [`../../ops/blackbox.yml`](../../ops/blackbox.yml) | Blackbox exporter module `http_readyz` |
| [`../../ops/prometheus-scrape.example.yml`](../../ops/prometheus-scrape.example.yml) | Scrape job `pulseroom-readyz` → `probe_success` |
| [`../../ops/prometheus-alerts.yml`](../../ops/prometheus-alerts.yml) | Alert rules; `page: "true"` → human |
| [`../../ops/alertmanager.yml`](../../ops/alertmanager.yml) | Routes `page=true` to `pulseroom-oncall` receiver |

**Operator steps (once per environment):**

1. Run blackbox-exporter with `ops/blackbox.yml`.
2. Point Prometheus at your public `https://…/readyz` via the scrape example; load the alert rules.
3. Run Alertmanager with `ops/alertmanager.yml`, replacing the placeholder webhook with PagerDuty /
   Opsgenie / email-to-SMS so a human is paged ([`on-call.md`](on-call.md)).
4. Confirm a forced `/readyz` failure produces `PulseRoomDown` and reaches on-call.

Until step 3 is wired to a real pager, the pack is complete but the page path is not live — treat
that as an environment go-live checklist item, not an application code gap.

## Alerts

| Alert | Condition | Severity |
| --- | --- | --- |
| Site down | external `/readyz` fails twice consecutively | page |
| Error spike | `level=ERROR` rate > 10× the 1-hour baseline for 5 minutes | page |
| Readiness flapping | `/readyz` non-200 more than 3 times in 10 minutes | page |
| Broadcast failures | `realtime broadcast failed` > 10/minute | page - Redis is degraded |
| Login throttling spike | `login throttled` > 100/minute | investigate - credential stuffing |
| Rate limit spike | API 429s > 20% of API requests for 10 minutes | investigate |
| Cursor table growth | `DeliveryCursor` row count growing week over week | investigate - the sweep is not running |
| Orphan attachments | unclaimed attachments older than 48h | investigate - the sweep is not running |

## Scheduled maintenance

The `maintenance` compose service runs these; on another platform, schedule them as cron jobs.
Each is idempotent and safe to run concurrently with live traffic.

| Command | Cadence | Purpose |
| --- | --- | --- |
| `purge_delivery_cursors` | daily | drop cursors for sessions that stopped reconnecting |
| `purge_orphan_attachments` | daily | delete uploads no message ever claimed |
| `apply_retention` | daily | enforce per-workspace retention windows |
| `verify_integrity` | daily | assert per-room sequence invariants |

`verify_integrity` exits non-zero on a problem - wire that exit code to an alert.
