# Runbook

Short procedures for the failures this system is expected to have. Start every investigation from a request id (response header `X-Request-ID`, also in the access log) or an intake id.

## An intake has status `needs_human_review` and a `failure` message

The workflow could not finish. The client's message is safe in the intake record.

1. `GET /v1/intakes/{id}/trace`. Find the last step with `status: "error"`.
2. Read `error`:
   - `llm_error: ...` on every attempt: the provider was unreachable or rejecting calls. Check the provider's status and your key and quota. Then `POST /v1/intakes/{id}/rerun`.
   - `invalid_output: ...` on every attempt: the model kept breaking the contract. Compare `input_redacted` and `output_redacted` for that step. If the message is unusual (another language, very long, mostly an attachment list), handle it by hand. If ordinary messages fail this way, it is a prompt or model regression: see the next section.
3. If several intakes fail at the same step, check whether `prompt_version` or `model` on the runs changed recently.

## Output quality dropped after a prompt or model change

1. `python -m evals.run_evals --provider anthropic` on the current commit and on the last good commit. Compare the `failures` lists.
2. Add the real miss as a new line in `evals/cases.jsonl` before changing the prompt, so the fix is measured.
3. Change the prompt, bump `PROMPT_VERSION`, rerun the evals, then ship through staging.

Roll back by redeploying the previous image; prompts are in code, so code and prompts roll back together.

## Approved intakes are not appearing in the CRM

1. `GET /v1/outbox` as an admin. Look at `status`, `attempts`, `last_error`, `next_attempt_at`.
   - `pending` with a 5xx or transport error: the CRM is down or slow. Rows retry on their own with backoff. `POST /v1/outbox/flush` delivers rows that are due.
   - `pending` with attempts at 0 and no error: no worker is running, or `CRM_PROVIDER` is `none`. Check `/readyz`.
   - `sending` for more than five minutes: a worker died mid-delivery. The row is reclaimed automatically on the next pass.
   - `dead` with a 4xx: the CRM rejected the request (bad token, validation). Fix the cause; these are not retried.
2. To requeue a dead row after fixing the cause (run against the database, and record why in the incident notes):
   `UPDATE outbox SET status='pending', attempts=0, next_attempt_at='2000-01-01T00:00:00+00:00' WHERE id='out_...';`
   Delivery is idempotent on the intake id, so a requeue cannot create a duplicate matter in a CRM that honours the idempotency key.

## Audit integrity check fails

`GET /v1/audit` returns `integrity.ok: false` with `first_bad_seq`.

Treat this as a security incident, not a bug. Do not write to the database. Snapshot it, record who had database access, and compare against the most recent backup to see which entry changed.

## Suspected cross-tenant exposure

1. Revoke the affected keys (`db.revoke_api_key`).
2. Pull the access log for the request ids involved and the audit entries for the resource (`intake.viewed` records every read of an intake).
3. Reproduce with a test in `tests/test_security.py` before fixing. Every tenant-data query must go through `Repo`.

## Deploy checklist

1. CI green (tests, eval gate, staging smoke test).
2. Deploy to staging; run `python -m scripts.smoke_test` against it.
3. If prompts or the model changed, run the evals with the real provider and record the result in the pull request.
4. Deploy to production; run the smoke test with a key for an internal test tenant.
