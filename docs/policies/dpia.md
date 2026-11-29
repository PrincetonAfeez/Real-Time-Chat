# Data Protection Impact Assessment (DPIA)

*Template DPIA for a PulseRoom deployment. It records the assessment the software makes possible;
the deploying organisation is the data controller and must review, adapt, and sign it. Replace the
bracketed fields and the sign-off before relying on it.*

- **Controller:** [organisation]
- **DPO / owner:** [name, contact]
- **Assessment date:** [date] — **Review due:** [date + 12 months]
- **System:** PulseRoom — workspace real-time chat
- **Version assessed:** [git SHA / release]

## 1. Is a DPIA required?

A DPIA is required under GDPR Art. 35 where processing is "likely to result in a high risk". This
system processes **communications content** and **account identifiers** at potentially large
scale. That is enough to warrant a DPIA even though the system does **not** do the things that most
sharply raise risk — no special-category data by design, no profiling, no automated
decision-making, no systematic monitoring of a public space, no children's data as a target
audience. Conclusion: **DPIA warranted; risk is moderate, not inherently high.**

## 2. Description of the processing

| Question | Answer |
| --- | --- |
| **Nature** | Storing and delivering messages, threads, reactions, and file attachments within workspaces; account authentication. |
| **Scope** | Account data (username, email, password hash), message content, uploaded files, membership associations, delivery/read state, an audit trail. Volume scales with the deployment. |
| **Context** | Workplace/team communication. Access is invitation-only per workspace; no public posting, no self-service signup. |
| **Purpose** | Operating the chat service the customer subscribed to. No secondary use, no analytics, no advertising, no model training. |
| **Data sources** | Directly from data subjects (their messages and account details). |
| **Retention** | Per-workspace configurable window enforced daily; audit trail retained; ephemeral state (presence/typing) expires in seconds. See [`data-retention.md`](data-retention.md). |

Full data inventory: [`data-retention.md`](data-retention.md). Data flows and subprocessors:
[`subprocessors.md`](subprocessors.md).

## 3. Consultation

- **Data subjects:** covered by the terms and privacy policy presented at every account-creating
  surface ([`/legal/terms/`](../../templates/legal/terms.html),
  [`/legal/privacy/`](../../templates/legal/privacy.html)).
- **Processors:** the infrastructure providers listed in the subprocessor register.
- **Internal:** engineering (security posture), whoever holds the DPO function. [record dates]

## 4. Necessity and proportionality

| Principle | How it is met |
| --- | --- |
| Lawful basis | Contract (Art. 6(1)(b)) for members; the customer establishes the basis for its users. |
| Purpose limitation | Data is used only to operate the service; no secondary processing exists in code. |
| Data minimisation | Message bodies are never logged; error reports carry no PII; the DSAR export excludes third-party content. |
| Accuracy | Users edit their own account fields and their own recent messages (with an edit trail). |
| Storage limitation | Retention windows enforced by `apply_retention`; ephemeral state is TTL-bound. |
| Rights | Access, erasure, restriction, and portability are all supported — see [`data-subject-requests.md`](data-subject-requests.md). |
| Security | See [`security.md`](security.md): TLS, hashed credentials, central authorization, tenant isolation, immutable audit trail, CSP, login throttling, optional MFA. |

## 5. Risks to data subjects

| # | Risk | Likelihood | Severity | Inherent |
| --- | --- | --- | --- | --- |
| R1 | Cross-workspace data exposure (tenant isolation failure) | Low | High | Medium |
| R2 | Account takeover via credential guessing | Low | High | Medium |
| R3 | Unauthorized read of a private room's messages or files | Low | Medium | Low |
| R4 | Excessive retention of message content | Low | Medium | Low |
| R5 | Tampering with or loss of the audit record | Low | Medium | Low |
| R6 | Data loss (no recoverable backup) | Low | High | Medium |
| R7 | A leaked API token reads more than intended | Low | Medium | Low |

## 6. Measures to address each risk

| # | Measures | Residual |
| --- | --- | --- |
| R1 | Central `access_for` resolver; every surface scoped by `visible_rooms_queryset`; a dedicated cross-tenant test suite (`operations/test_isolation.py`); tokens workspace-scoped. | Low |
| R2 | PBKDF2 hashing; per-username **and** per-IP login throttling; **optional TOTP MFA** with single-use recovery codes; session key cycled on login. | Low |
| R3 | Room membership checked on connect and re-checked every 30 s; attachments served through an authorization-checked view (404, not 403, on denial), never a public bucket. | Low |
| R4 | Configurable retention enforced daily; redaction keeps sequence integrity while destroying content, edits, reactions, and blobs. | Low |
| R5 | Audit trail is append-only **at the database layer** (triggers), not only in code; admin add/change/delete disabled. | Low |
| R6 | `backup_database` + a **verified** `restore_drill` (runs in CI against Postgres and measures RTO); DR targets documented. | Low |
| R7 | Tokens are hashed at rest, shown once, workspace-scoped, revocable, and disabled when their owner's membership is suspended. | Low |

## 7. Outcome

Residual risk after measures: **Low.** No processing remains that is "high risk" and unmitigated,
so consultation with the supervisory authority under Art. 36 is **not** required for a standard
deployment.

Known limitations that a controller must weigh (none of which is a defect — see
[`compliance-mapping.md`](compliance-mapping.md)): third-party firm pen-test not commissioned
(in-house review on file in [`security-review.md`](security-review.md)); MFA optional rather than
mandatory; single region with no residency selector.

## 8. Sign-off

| Role | Name | Date | Signature |
| --- | --- | --- | --- |
| Assessment owner | | | |
| DPO | | | |

*Not signed while these fields are blank. This template does not constitute legal advice; have it
reviewed by qualified counsel before relying on it.*
