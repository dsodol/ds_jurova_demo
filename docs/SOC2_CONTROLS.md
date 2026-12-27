# SOC 2 readiness notes

This maps what the code does today to the AICPA Trust Services Criteria, and lists the gaps. It is a starting inventory for readiness work, not an audit result. Most of SOC 2 is organisational (policies, people, evidence over time); code can only cover part of it.

Scope assumed: Security (the common criteria, required), plus Confidentiality and Availability, which a law-firm customer is likely to ask about.

## Controls in the code

| Criteria | Control | Where | Evidence it works |
|---|---|---|---|
| CC6.1 Logical access | API keys are random 256-bit values, stored as hashes, revocable | `app/security.py`, `app/db.py` | `test_keys_are_stored_hashed_only`, `test_revoked_key_stops_working` |
| CC6.1 Tenant separation | All data access goes through a tenant-bound repository | `app/db.py` (`Repo`) | `test_other_tenant_cannot_see_or_act_on_an_intake`, `test_conflict_lists_do_not_cross_tenants`, the static SQL scan |
| CC6.3 Least privilege | Three roles; public form key cannot read; conflict clearance needs admin plus a note | `app/main.py` | `test_intake_key_can_submit_but_learns_nothing`, `test_only_admin_with_note_can_clear_a_conflict` |
| CC6.1 Private deployments | Optional shared password (HTTP Basic) in front of every page and route; the service can be set to refuse to start without one; behind it, the workspace key and the mock-CRM token are not the published ones | `app/main.py`, `app/config.py` | `tests/test_private.py` |
| CC6.6 Browser hardening | Console under a content security policy with no inline script; no framing; `nosniff`; HSTS outside dev | `app/main.py`, `app/static/` | `test_console_runs_under_a_policy_that_forbids_inline_script`, `test_security_headers_on_every_response` |
| CC6.6 Boundary protection | Input size limits, per-key rate limit, API docs disabled in prod | `app/schemas.py`, `app/rate_limit.py` | `test_input_validation`, `test_rate_limit_per_key` |
| CC6.7 Data in transit to vendors | Only the CRM and the LLM provider receive client data; prod refuses a non-HTTPS CRM URL | `app/config.py`, `app/integrations/clio.py`, `app/llm/anthropic_client.py` | `test_prod_refuses_plaintext_crm_url` |
| CC9.2 Vendors / C1.1 | Public-API lookups send only organisation names and dates; names of people never leave | `app/workflow/enrichment.py` | `test_only_organisation_names_are_sent_out` |
| CC7.2 Monitoring | Structured access logs with request ids; step traces; health and readiness endpoints | `app/main.py`, `app/workflow/runner.py` | Smoke test |
| CC7.2 Audit trail | Append-only, hash-chained log of creates, views, decisions and CRM deliveries | `app/audit.py` | `test_audit_log_rejects_edits_and_detects_tampering` |
| CC7.3 / CC7.4 Incident handling | Runbook; failed automation routes to a human; dead-lettered deliveries are audited | `docs/RUNBOOK.md`, `app/integrations/outbox.py` | `test_provider_outage_routes_to_human_and_keeps_the_lead`, `test_outage_backs_off_then_dead_letters_and_is_audited` |
| CC8.1 Change management | CI runs tests, an eval gate and a staging smoke test on every pull request; prompts are versioned and recorded per run | `.github/workflows/ci.yml`, `app/llm/prompts.py` | CI history |
| C1.1 Confidentiality | PII redacted from traces, errors and logs; audit entries carry ids only | `app/security.py` | `test_traces_and_audit_hold_no_contact_details`, `test_redact` |
| PI1 Processing integrity | Schema-validated model output; deterministic routing; at-least-once CRM delivery with idempotency keys and a single-sender claim per row | `app/workflow/`, `app/integrations/outbox.py` | `test_two_workers_never_deliver_the_same_row`, eval suite |
| PI1 Processing integrity | A decision is atomic: simultaneous approve/reject requests yield one outcome; a late workflow run cannot overwrite it | `app/main.py`, `app/db.py` | `test_simultaneous_decisions_produce_exactly_one_outcome`, `test_a_late_workflow_run_cannot_overwrite_a_decision` |
| PI1 Agent limits | The tool-using agent is bounded, can only add to the conflict check, and cannot send a person's name out | `app/workflow/agent.py` | `tests/test_agent.py` |
| PI1 Feedback loop | Lawyers' corrections are recorded, audited and exportable as regression cases | `app/main.py` | `test_feedback_is_recorded_audited_and_exported_as_eval_cases` |
| A1.1 Capacity / cost | Per-key rate limit; daily cap on paid-model runs that keeps the lead | `app/rate_limit.py`, `app/main.py` | `test_rate_limit_per_key`, `test_daily_model_budget_caps_paid_runs_but_not_the_mock` |
| A1.2 Recovery | Outbox survives restarts; abandoned deliveries are reclaimed after a lease | `app/integrations/outbox.py` | `test_row_abandoned_mid_send_is_reclaimed_after_the_lease` |

## Gaps, roughly in priority order

1. **Encryption at rest and key management.** The database is plaintext on disk. Needs managed-database encryption or application-level encryption for `raw_text` and `result_json`, with keys in a KMS.
2. **Secrets.** CRM tokens and the LLM key come from environment variables. Needs a secrets manager, rotation, and per-tenant CRM credentials.
3. **Human access.** No SSO or MFA; staff use shared API keys in the console. Needs named user accounts so the audit log identifies a person, plus periodic access reviews.
4. **Retention and deletion.** Nothing expires. Needs a retention schedule per tenant and a deletion path that reconciles with the append-only audit log (the log holds ids, not client data, which is what makes that possible).
5. **Vendor management.** The LLM provider and the CRM are subprocessors. The LLM provider sees the intake text and, through the agent's conflict-list tool, names from the firm's conflict list that resemble a party in the intake. Needs data-processing agreements, a record of each vendor's retention and training terms, and a customer-facing subprocessor list.
6. **Backups and restore tests.** None. Needs scheduled backups and a rehearsed restore with a recorded recovery time.
7. **Alerting.** Logs exist but nothing pages anyone. Needs alerts on dead-lettered deliveries, failed-run rate and audit-chain verification failures.
8. **Audit-chain anchoring.** The chain detects edits but an attacker with full database access could rebuild it. Needs the latest hash exported to separate storage on a schedule.
9. **Dependency and image scanning** in CI, and branch protection requiring review.
10. **Policies and evidence.** Access, change, incident and vendor policies; onboarding and offboarding records; risk assessment. None of this lives in a repository.

## Privacy note

Intake messages contain personal information and often sensitive facts. For Canadian firms, PIPEDA and law-society confidentiality rules apply in addition to SOC 2. Before real client data: confirm where the LLM provider processes and stores data, whether prompts are retained, and get the firm's written sign-off.
