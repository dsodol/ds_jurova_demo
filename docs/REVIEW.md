# Adversarial review

Version reviewed: 0.3.0, on the live demo and this repository.

Stance: a hiring engineer at a legal-intake AI company who would rather find a reason to say no. Each requirement in the job posting is a checkbox. A box is ticked only where there is evidence a stranger can check; "the code exists" is not evidence that it works.

## Verdict

Of 17 checkboxes, 12 are ticked, 2 are ticked in structure but unproven on a real model, 1 is partly met, and 2 depend on the candidate personally. The largest gap is the same one in every row it touches: **nothing here has run on a real language model yet.**

## Checklist against the posting

| # | Requirement | Verdict | Evidence | What a skeptic still says |
|---|---|---|---|---|
| 1 | Set technical direction | Ticked | README: the "model proposes, code decides" rule, the failure table, the known-limits list | Direction for a demo, not for a product with customers |
| 2 | Build features | Ticked | Working service, live at the demo URL | |
| 3 | Maintain a staging environment | Ticked | `docker-compose.staging.yml`; CI builds the image and smoke-tests the stack on every push | It is rebuilt per CI run, not a long-lived environment |
| 4 | Multi-step LLM workflows | Structure only | Five schema-checked steps, repair retries, traces; 98 tests | Runs on a rule-based stand-in. No real model call has ever completed |
| 5 | Agent workflows | Structure only | `app/workflow/agent.py`: a tool-using agent with turn and tool budgets, grounding and fallback; `tests/test_agent.py` | The scripted stand-in always picks sensible tools. A real model's choices are untested |
| 6 | Prompt refinement | Ticked for the machinery | Versioned prompts recorded per run; eval gate in CI; lawyer feedback exported as eval cases; one-click live-eval workflow | No refinement cycle has happened, because no real output exists to refine |
| 7 | Failure investigation | Ticked | Per-attempt step traces; `docs/DEBUG_LOG.md` has four real incidents with diagnosis, fix and regression test | |
| 8 | Integrations with software law firms use | Partly | Two real public APIs called live (GLEIF, Nager.Date) with timeout, retry, cache and degradation; a Clio-style adapter with retries, idempotency and an outbox | The practice-management adapter has only ever talked to the bundled mock |
| 9 | Troubleshoot production issues | Ticked | Public deployment; structured logs with request ids; health checks; `docs/RUNBOOK.md`; two of the four incidents were found on running servers | One small service, no real traffic |
| 10 | Lead SOC 2 preparation | Ticked as an inventory | `docs/SOC2_CONTROLS.md`: each control names the test that proves it (all verified to exist), plus a ranked gap list | No policies, no evidence period, no auditor. The document says so |
| 11 | Work with lawyers, gather feedback | Ticked for the mechanism | Review console; decision notes; "Was this analysis right?" feeding the eval set | No lawyer has used it |
| 12 | Hands-on LLM workflow or API integration | Ticked on API integration | Live calls visible in the console's Integrations panel | See row 4 for the LLM half |
| 13 | Reviewing and debugging AI-written code | Candidate | `docs/DEBUG_LOG.md` shows the method | The candidate must be able to explain every incident unaided |
| 14 | Multi-tenant SaaS (nice to have) | Ticked | Tenant-bound repository, cross-tenant tests, static SQL scan | SQLite, one process |
| 15 | Production operations (nice to have) | Ticked at small scale | Rows 3 and 9 | |
| 16 | A demo, a repo or a walkthrough | Ticked | Live demo with an on-page guide and expected results per sample; public repo; README | First load after idle can take a minute on the free plan |
| 17 | What you owned, how you tested it, one thing that went wrong | Candidate | Testing and failures are documented here | "What you owned" has to be written by the person, truthfully |

## Attacks tried

| Attack | Result |
|---|---|
| Typed three realistic messages of my own (car crash, unpaid wages, one in French) | **Weak.** All three came back "other, needs human review". The stand-in handles wording close to the samples. Vocabulary widened a little; the real fix is a real model. Disclosed on the front page |
| Eight approve and reject requests at one intake at once | **Bug found and fixed.** An intake could be approved, sent to the CRM, and then rejected. See debug log entry 4 |
| 40 intakes in parallel, then 12 approvals in parallel | Held: no errors, 12 contacts and 12 matters, audit chain intact |
| HTML and script tags in an intake | Rendered as text. Console now also runs under a content security policy with no inline script |
| Response headers | **Gap found and fixed.** None were set. Now `nosniff`, no framing, `Referrer-Policy`, HSTS |
| Prompt injection and delimiter smuggling in an intake | Delimiters stripped, outputs schema-bound, routing decided by code. Only verified against the stand-in |
| Agent told to loop, to look up a person, to invent a name | Cut off at 6 tool calls; lookup refused; invented name dropped |
| Another firm's key against an intake, its trace, its feedback | 404 every time |
| Malformed JSON, 10,001-character message, bad ids | 422 or 404, no 500 |
| Public APIs unreachable | Intake completes; the lookup is recorded as unavailable |
| CRM down, slow, or two workers at once | Retries, backoff, dead-letter with audit entry, one delivery |
| Edit the audit log with database access | Triggers refuse; with triggers dropped, the hash chain reports the first altered entry |
| A masked, unlabelled box at the top of the demo | **Confusing, fixed.** Hidden in the demo; labelled elsewhere |
| Push to GitHub and expect the demo to update | **Does not happen.** Render's auto-deploy is not firing; each release needs a manual deploy |

## What stays open

These cannot be closed from inside the repository.

1. **Run it on a real model.** Set `LLM_PROVIDER=anthropic` and add `ANTHROPIC_API_KEY` in the Render dashboard. The blueprint already caps analysed intakes at 150 a day. Then run the "evals (live model)" workflow and fix what it finds. This single step moves rows 4, 5, 6 and 12 from "structure" to "shown".
2. **Point the CRM adapter at a real sandbox.** A Clio developer account would turn row 8 from "partly" to "ticked". Field names and duplicate handling are the likely surprises.
3. **Write the application email in your own words**, including that the project was built with an AI coding agent. The commit history is authored by "Claude" and anyone who opens it will see that.
4. **Put it in front of one lawyer** for fifteen minutes and record what they say with the feedback control.
5. **Decide on the hosting plan.** The free plan's cold start is the first thing a reviewer experiences.
