# Debug log

Problems found while building this, how each was diagnosed, and what changed.

## 1. One approved intake was delivered to the CRM twice

**Found by:** the live smoke test, not the unit tests. All 55 tests were passing at the time.

**Symptom.** After the first run against real processes (app plus mock CRM with its first two writes failing), the smoke test passed, but the mock CRM reported 6 write requests. The expected count was 4: two simulated 503s, one contact, one matter.

**Diagnosis.**

1. The audit log for the tenant had five entries, and the last two were both `crm.delivered` for the same outbox id. So the outbox row had been processed twice, rather than the adapter retrying too often.
2. The mock CRM's request log showed two client ports interleaved: one connection got 503, the other got 503, then each created a contact and a matter. Two delivery passes were running at the same moment.
3. The cause: approving an intake starts a background delivery, and the smoke test then calls `POST /v1/outbox/flush`. Both passes ran `SELECT ... WHERE status='pending'`, both saw the row, and both sent it. The retry delay during the simulated outage made the window wide enough to hit every time.

The CRM ended up with one contact and one matter only because the adapter sends an idempotency key and the mock honours it. Against an API that ignores that header, this would have created a duplicate matter for a real client.

**Why the tests missed it.** In the test client, the background task finishes before the next request starts, so two passes never overlapped.

**Fix.** `app/integrations/outbox.py`: a worker now claims a row with a compare-and-set update (`pending` to `sending`, matching the status and timestamp it read) and skips the row if the update changes nothing. The claim acts as a five-minute lease, so a row abandoned by a crashed worker is picked up again.

**Regression tests.** `test_two_workers_never_deliver_the_same_row` uses a CRM stub that starts a second delivery pass from inside the first one's request; it failed before the fix and passes after. `test_row_abandoned_mid_send_is_reclaimed_after_the_lease` covers the lease. The smoke test was rerun three times against live processes: 3 deliveries, 8 CRM writes (2 simulated failures plus 6), 3 `crm.delivered` audit entries.

**Takeaway.** Idempotency at the receiver hid a concurrency bug at the sender. Counting side effects at the far end (requests seen by the CRM, audit entries written) caught what status checks did not.

## 2. A test asserted the wrong failure order

`test_crash_between_contact_and_matter_is_safe_to_retry` first tried to make "the second CRM write" fail by pre-setting the mock's request counter. The counter increments before the check, so the first write failed instead and the assertion `contacts == 1` saw 0. The mock gained an explicit `fail_kinds` switch (fail all matter writes, for example), which states the intent directly.

## 3. The detail panel rendered `[object HTMLDivElement]`

**Found by:** driving the redesigned console in a headless browser. The API tests could not see it, and the server log showed every request returning 200.

**Diagnosis.** The page showed the intake header followed by a comma-separated list of `[object ...]` strings. The new `analysis()` function returns an array of elements, and that array was passed as one argument to `replaceChildren`, which stringifies anything that is not a node. The `el()` helper flattened only one level, and this call did not go through it at all.

**Fix.** One `clean()` helper flattens to any depth and drops empty values; both `el()` and the detail panel use it. The browser walkthrough now runs all five samples and asserts on the rendered routing line for each.

## 4. One intake could be both approved and rejected

**Found by:** an adversarial pass that fired eight approve and reject requests at the same intake at the same moment, against a running server.

**Symptom.** Across six intakes, 48 requests returned twelve 200s where six were expected, plus two 500s. Each intake had been "decided" twice.

**Diagnosis.** The server log showed `sqlite3.IntegrityError` on the outbox's unique idempotency key for the 500s: two approvals of one intake had both tried to enqueue a CRM delivery. The handler read the intake's status, checked "already decided?", and only then opened a transaction to write. Two requests could both read "qualified" before either wrote. Two approvals collided on the unique key and one crashed; an approval and a rejection did not collide at all, so the intake was approved, sent to the CRM, and then marked rejected.

The sequential tests could not show this, and neither could the earlier 12-way parallel test, which approved twelve different intakes.

**Fix.** `app/main.py`: the status is now read inside the same `BEGIN IMMEDIATE` transaction that writes the decision, so the check and the write are one step. Separately, the workflow's final write became conditional (`only_if_undecided`), so a rerun that finishes after a decision cannot overwrite it.

**Regression tests.** `test_simultaneous_decisions_produce_exactly_one_outcome` fires eight decisions at once and requires exactly one 200 and seven 409s; it fails on the old handler. `test_a_late_workflow_run_cannot_overwrite_a_decision` covers the rerun case. The same race script against the fixed server: six 200s, forty-two 409s, no errors.
