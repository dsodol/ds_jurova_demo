# IntakeFlow

[![ci](https://github.com/dsodol/ds_jurova_demo/actions/workflows/ci.yml/badge.svg)](https://github.com/dsodol/ds_jurova_demo/actions/workflows/ci.yml)

AI-assisted client intake for law firms. A prospective client's message goes through a multi-step LLM workflow, a lawyer reviews the result, and approved intakes are pushed to the firm's practice-management system.

It is a small multi-tenant service: one deployment serves several firms, each with its own keys, conflict list, intakes and audit trail.

**Live demo: https://intakeflow-demo.onrender.com** It opens the review console with a fictional firm and five one-click sample intakes. It runs on a free hosting plan, so the first load after an idle period can take up to a minute.

![Review console](docs/console.png)

> All data in this repository is fictional. Nothing here is legal advice, and the limitation-date logic is a screening heuristic that a lawyer must confirm.

## What happens to an intake

```
client message
   │
   ▼
1. extract          LLM    name, contact, opposing parties, incident date, jurisdiction
2. classify         LLM    practice area + confidence
3. investigate      agent  chooses tool calls: company registry (GLEIF API), the firm's conflict list
4. conflict check   code   fuzzy match against the firm's client and adverse-party list
5. triage           LLM    urgency; then a code guard forces "high" near a limitation date
6. deadline check   API    Nager.Date: does the limitation estimate fall on a weekend or public holiday?
7. draft            LLM    summary and follow-up questions for the reviewing lawyer
8. decide           code   qualified | needs_human_review | needs_conflict_review | refer_out
   │
   ▼
lawyer approves or rejects  ──approve──▶  outbox  ──▶  CRM (contact + matter)
```

The split between "LLM" and "code" is the main design decision. The model proposes; deterministic rules decide anything the firm must be able to rely on. A model reply cannot clear a conflict, hide a limitation flag, or qualify an intake by itself.

### The agent step

Step 3 is a tool-using agent (`app/workflow/agent.py`), the one place where the model decides what to do next. A fixed pipeline cannot guess that the intake's "Borealis Freight" is the firm's client "Borealis Freight Systems Inc."; a model that can look names up and try spellings can. It has two tools: the public company registry and a search of the firm's conflict list.

It is fenced in so it can run unattended:

- At most 4 model turns and 6 tool calls. A runaway loop is cut off and the intake continues.
- It can only add names to the conflict check. It cannot remove a name or clear a hit.
- A name it proposes is kept only if that name appears in the intake or in a tool result, so an invented name cannot raise a false alarm.
- The registry tool refuses names that do not look like organisations, even when the model asks, so a person's name cannot be sent to a third party.
- If the agent fails, the fixed registry lookup runs instead. The intake never fails at this step.

Each turn and each tool call is a row in the step trace. `tests/test_agent.py` covers every one of these limits.

### Feedback from lawyers

Under each analysis the console asks "Was this analysis right?". A lawyer can confirm it or say which field was wrong and what it should have been. `GET /v1/feedback/eval-cases` exports those corrections in the format of `evals/cases.jsonl`, so a real miss becomes a regression case before the prompt is changed.

## Integrations

Three outbound integrations, each behind a small interface and each tested against failure.

| Integration | Kind | What it does here | Code |
|---|---|---|---|
| [GLEIF LEI register](https://www.gleif.org/en/lei-data/gleif-api) | Real public API, no key | Looks up organisations named on the other side. Returns the registered legal name, jurisdiction and status. Registered names are also fed into the conflict check, so a client known under its legal name is caught even when the intake uses a shorter one | `app/integrations/public_apis.py` |
| [Nager.Date](https://date.nager.at/Api) | Real public API, no key | Checks whether the limitation estimate lands on a weekend or a public holiday in the province, and gives the next business day | `app/integrations/public_apis.py` |
| Practice-management system | Clio-style REST API; a bundled mock stands in for a real account | Creates the contact and the matter when a lawyer approves | `app/integrations/clio.py`, `outbox.py` |

How the public-API calls are made safe to depend on:

- **Bounded.** 4-second timeout, one retry on 5xx, 429 or a transport error, none on other 4xx.
- **Cached.** Responses are cached for six hours; a year of holidays is one request.
- **Optional.** A failed lookup is recorded in the result and the trace, and the intake carries on. An outage of either service never blocks an intake.
- **Conservative.** The business-day result is information for the lawyer. Urgency is always computed from the earlier, unadjusted date.
- **Private.** Only names that look like organisations (Inc, Ltd, Corp and so on) are sent to the registry, and only a date is sent to the calendar. Names of people never leave the system; a test asserts this.
- **Observable.** `GET /v1/integrations` reports calls, cache hits, last latency and last error per service. The console shows it live.

Tests run offline against responses recorded from the real services (`tests/fixtures/`). `RUN_LIVE=1 python -m pytest tests/test_public_apis.py` runs the same assertions against the live APIs.

## Quickstart

Requires Python 3.11 or later. No API key is needed: the default LLM provider is a deterministic mock.

```bash
pip install -r requirements.txt
python -m scripts.seed                       # prints API keys for two demo firms
uvicorn --factory app.main:create_app        # http://localhost:8000  (review console at /, API docs at /docs)
```

Submit an intake with a staff key from the seed output:

```bash
curl -s localhost:8000/v1/intakes -H "X-API-Key: $STAFF_KEY" -H "Content-Type: application/json" \
  -d '{"text": "I am Marcus Lee. I was fired by Northwind Logistics Inc. last week without severance. marcus.lee@example.com"}'
```

That one comes back `needs_conflict_review`, because Northwind is on the demo firm's client list.

To use a real model instead of the mock:

```bash
export LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=...   # model set by ANTHROPIC_MODEL
python -m evals.run_evals --provider anthropic        # measure before trusting it

export LLM_PROVIDER=gemini GEMINI_API_KEY=...         # model set by GEMINI_MODEL
python -m evals.run_evals --provider gemini --delay 20   # a free key has low per-minute limits
```

## API

| Method and path | Role | Purpose |
|---|---|---|
| `POST /v1/intakes` | intake, staff, admin | Submit a message and run the workflow |
| `GET /v1/intakes`, `GET /v1/intakes/{id}` | staff, admin | List and read |
| `GET /v1/intakes/{id}/trace` | staff, admin | Every attempt of every step, PII redacted |
| `POST /v1/intakes/{id}/rerun` | staff, admin | Run the workflow again |
| `POST /v1/intakes/{id}/decision` | staff, admin | Approve or reject. Clearing a conflict needs an admin and a note |
| `POST /v1/parties` | admin | Add to the conflict list |
| `GET /v1/outbox`, `POST /v1/outbox/flush` | admin | CRM delivery status; deliver due rows now |
| `POST`, `GET /v1/intakes/{id}/feedback` | staff, admin | Record or read a lawyer's verdict on the analysis |
| `GET /v1/feedback/eval-cases` | admin | Corrections exported as eval cases |
| `GET /v1/audit` | admin | Audit entries plus a hash-chain integrity check |
| `GET /v1/integrations` | staff, admin | Live status of the LLM, public APIs and CRM delivery |
| `GET /v1/demo` | none | Whether this deployment is the public demo (and, only then, its published key) |
| `GET /healthz`, `GET /readyz` | none | Liveness and readiness |

The `intake` role is for a public web form. It can submit, and receives only `{id, status: "received"}`, so the form learns nothing about the firm's analysis or its conflicts.

## How failures are handled

| Failure | Behaviour |
|---|---|
| Model returns prose, a code fence or truncated JSON | Tolerant parser; if still invalid, a repair turn tells the model what was wrong |
| Model returns a value outside the schema | Rejected by Pydantic (`extra="forbid"`, enums, ranges), then retried |
| Provider timeout or 5xx | Retried with backoff; after `MAX_STEP_ATTEMPTS` the intake goes to a human with the failure recorded. The lead is never dropped |
| Provider rate limit (a free Gemini key) | A per-minute limit is waited out once, for as long as the provider asks, up to 20 seconds. A daily quota fails at once, because waiting cannot help. The intake then goes to a human like any other failure |
| Provider blocks the prompt or returns nothing | Treated as a failure of the step, not as an empty answer |
| Client text tries to inject instructions | Delimiter tags are stripped from client text, the system prompt marks it as data, and outputs are schema-bound. Final routing is code |
| Public API down, slow or changed shape | Timeout, one retry, then the step is traced as an error and the intake continues without that enrichment |
| CRM down or rate limiting | Adapter retries 429/5xx; the outbox retries later with backoff, then dead-letters and writes an audit entry |
| The agent loops, invents a name or asks for a person lookup | Cut off at its budget; ungrounded names dropped; the tool refuses. See "The agent step" |
| Two people decide the same intake at once | The decision reads and writes the status under one write lock: exactly one wins, the rest get 409 |
| Model budget used up (public deployment on a paid model) | The intake is stored and routed to a person without analysis; nothing is dropped |
| Two delivery workers at once | Each outbox row is claimed with a compare-and-set before sending (see `docs/DEBUG_LOG.md`) |
| Worker dies mid-delivery | The claim is a 5-minute lease; delivery is idempotent on the intake id |

Every run stores the provider, model and prompt version, and each step attempt stores its redacted input, output, error and latency. `GET /v1/intakes/{id}/trace` is the starting point for any investigation; `docs/RUNBOOK.md` has the procedures.

## Security and tenancy

- **Tenant isolation.** Handlers never write SQL. They use a `Repo` bound to the caller's tenant, and every query in it filters on `tenant_id`. Another tenant's id returns 404, not 403. A test scans `Repo`'s SQL for a missing tenant filter.
- **Keys.** 256-bit random API keys, stored as SHA-256 hashes, shown once, revocable. Three roles.
- **PII.** Traces, error strings and logs are redacted (email, phone, SIN-shaped and card-shaped numbers). Access logs never contain bodies or credentials. Audit entries hold ids and statuses only.
- **Audit log.** Append-only (database triggers reject UPDATE and DELETE) and hash-chained per tenant, so tampering by someone with database access is detectable.
- **Browser hardening.** The console runs under a content security policy with no inline script, cannot be framed, and renders all server data as text. Every response carries `nosniff`, `X-Frame-Options` and `Referrer-Policy`; HSTS outside dev.
- **Spend cap.** `LLM_DAILY_INTAKE_BUDGET` limits analysed intakes per day on a paid model.
- **Private deployments.** `UI_PASSWORD` puts one password (HTTP Basic) in front of every page and API route; only `/healthz` stays open. `REQUIRE_UI_PASSWORD=1` makes the service refuse to start without one. Behind a password the workspace key and the mock-CRM token are no longer the published ones.
- **Config guards.** `APP_ENV=prod` refuses to start on the mock LLM, in demo mode, or with a non-HTTPS CRM URL.

`docs/SOC2_CONTROLS.md` maps these to SOC 2 criteria and lists what is still missing.

## Testing

```bash
python -m pytest                 # 127 tests (one more calls the real public APIs and runs only with RUN_LIVE=1): workflow, agent limits, failure injection, security, tenancy, races, public APIs, CRM delivery, the Gemini client, the password gate
python -m evals.run_evals        # 13 labelled cases, 39 field checks, gated in CI
bash scripts/staging_check.sh    # boots app + mock CRM (failing its first 2 writes), runs the smoke test
```

What the two eval modes tell you:

- **Mock provider** (CI default). The mock is keyword rules, so a pass shows that the pipeline, contracts, guards and routing work end to end. It says nothing about model quality.
- **`--provider anthropic` or `--provider gemini`.** Runs the same cases against the real model. This is the number that matters for prompt changes. It has not been run in this repository's history, because no API key was available when it was built; expect to tune prompts and add cases from real misses.

To run it without a key on your machine: add `ANTHROPIC_API_KEY` or `GEMINI_API_KEY` as a repository secret, then run the "evals (live model)" workflow from the Actions tab and pick the provider. The score, every miss, and every run that did not finish (with the provider's error) appear in the run summary.

CI also builds the Docker image and runs the staging stack from `docker-compose.staging.yml` (app, outbox worker, mock CRM), then the smoke test against the containers.

## Deploying the public demo

`render.yaml` is a [Render](https://render.com) Blueprint for the free plan: it builds the Dockerfile and starts the service in demo mode.

1. Open `https://render.com/deploy?repo=https://github.com/dsodol/ds_jurova_demo` and sign in with GitHub.
2. Apply the Blueprint. The service comes up at `https://<service-name>.onrender.com`.

Demo mode (`DEMO_MODE=1`) seeds one fictional firm, publishes an API key for it through `GET /v1/demo` so the console works without setup, and runs the mock CRM inside the same process, reached over HTTP through the production adapter. It refuses to start with `APP_ENV=prod`. Everyone with the link shares one workspace, and on the free plan the data resets whenever the service restarts.

Any host that runs a Docker image and sets `PORT` works the same way.

## A private deployment on a real model

For trying the workflow on a real model without opening it to everyone. `render.private.yaml` creates a second Render service from the `lab` branch. It is the same code as the public demo, with three differences:

- **A password in front of everything.** `UI_PASSWORD` turns on HTTP Basic authentication for every page and API route, the API reference included. The browser asks once, and any user name works. Only `/healthz` stays open, because the host polls it. With `REQUIRE_UI_PASSWORD=1` the service refuses to start without a password of at least 12 characters, so it cannot come up open by mistake.
- **Its own workspace key.** The published demo key is in this repository, so a private workspace does not use it. Its key is derived from the password and reaches the console only after the password has been given.
- **Gemini as the model.** `LLM_PROVIDER=gemini` with `GEMINI_API_KEY`. The client (`app/llm/gemini_client.py`) is plain REST against `generateContent`, which is stateless: nothing about an intake is kept on the provider's side as conversation state.

To create it:

1. Get an API key in Google AI Studio.
2. In the Render dashboard choose New, then Blueprint. Connect this repository, choose the branch `lab`, and enter `render.private.yaml` as the Blueprint Path.
3. Render asks for `UI_PASSWORD` and `GEMINI_API_KEY`. Enter them there. Render stores them, and they never reach this repository.

About a free Gemini key:

- Limits are set per model and shown in AI Studio. When this was written, free keys were reported to allow about 20 requests a day on `gemini-3.8-flash` and several hundred on Flash-Lite, which is why `gemini-3.5-flash-lite` is the default here. One intake is five to eight model calls; `AGENT=off` brings that down to four.
- Google may use what a free key sends to improve its products. Use fictional data only.
- Flash-Lite thinks at its "minimal" level by default, and Google notes that this can end multi-step tool use early. The investigation step is the one place where that matters. `GEMINI_THINKING_LEVEL` (`low`, `medium`, `high`) changes it. The conflict check itself is code and does not depend on it.
- The two Render services share the free plan's monthly instance hours. A sleeping service uses none.
- Like the public demo, the data resets whenever the service restarts. On the free plan that includes waking up after 15 idle minutes.

For work on prompts, the console shows what each step was sent and what the model answered, under "What each step received and returned".

## Staging

`docker-compose.staging.yml` runs the production image against the mock CRM, with a polling outbox worker. `MOCK_CRM_FAIL_FIRST=N` rehearses a CRM outage. Without Docker, `scripts/staging_check.sh` runs the same stack as local processes; CI runs it on every pull request.

## Layout

```
app/main.py              HTTP API, auth, roles
app/workflow/runner.py   step orchestration, validation, repair, tracing
app/workflow/agent.py    the investigator: bounded tool-using agent
app/workflow/rules.py    conflict check, limitation flag, final decision
app/llm/                 provider interface, Anthropic and Gemini clients, mock, versioned prompts
app/integrations/        public-API clients (GLEIF, Nager.Date), CRM adapter, mock CRM, outbox
app/workflow/enrichment.py   which names may be looked up, and graceful degradation
app/db.py                schema and the tenant-scoped repository
app/audit.py             hash-chained audit log
app/security.py          keys and redaction
evals/                   labelled cases and the scorer
tests/                   pytest suite
docs/                    SOC 2 mapping, runbook, debug log
```

## Known limits

- **Clio adapter is unverified against the real API.** Request shapes follow Clio's v4 conventions and are tested against the bundled mock only. Field names, OAuth and duplicate prevention need checking against Clio's current reference before real use.
- **No run against a real model yet.** The Claude client, including the agent's tool-use turn, is unit-tested for request shape and error handling but has never completed a real call. The Gemini client is written from Google's REST documentation and pinned by tests against a scripted transport; it has not completed a real call either. The public demo runs the rule-based stand-in, which reads the samples well and free-typed messages poorly.
- **The private deployment's password is one shared secret.** It keeps strangers out. It is not a login: there are no named users, and the audit log still identifies a key, not a person.
- **The workflow runs inside the request.** Fine for a demo; with a real model, move it to a queue and return 202.
- **SQLite, one CRM credential for all tenants, in-memory rate limiting.** Each is a single-instance simplification. Postgres with row-level security, per-tenant CRM credentials in a secrets manager, and a shared rate-limit store are the next steps.
- **Conflict matching is name similarity over the whole list.** It will miss aliases and will not scale past a few thousand parties without an index.
- **GLEIF only lists entities that hold an LEI**, which is mostly larger companies, funds and regulated firms. "Not found" means "no LEI", not "does not exist". A provincial or federal corporate registry would cover more, but those need keys.
- **The holiday calendar is Nager.Date's list of public holidays**, which is not identical to the holidays a court or statute recognises. It is a prompt to check, not a computation of the legal deadline.
- **Limitation logic covers one rule** (Ontario's basic two-year period, from the stated incident date) and ignores discoverability and exceptions.
- **No encryption at rest in the app.** Assumes disk-level encryption from the host.
