# IntakeFlow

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
1. extract          LLM   name, contact, opposing parties, incident date, jurisdiction
2. classify         LLM   practice area + confidence
3. registry lookup  API   GLEIF: is the organisation on the other side a registered legal entity?
4. conflict check   code  fuzzy match against the firm's client and adverse-party list
5. triage           LLM   urgency; then a code guard forces "high" near a limitation date
6. deadline check   API   Nager.Date: does the limitation estimate fall on a weekend or public holiday?
7. draft            LLM   summary and follow-up questions for the reviewing lawyer
8. decide           code  qualified | needs_human_review | needs_conflict_review | refer_out
   │
   ▼
lawyer approves or rejects  ──approve──▶  outbox  ──▶  CRM (contact + matter)
```

The split between "LLM" and "code" is the main design decision. The model proposes; deterministic rules decide anything the firm must be able to rely on. A model reply cannot clear a conflict, hide a limitation flag, or qualify an intake by itself.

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

To use Claude instead of the mock:

```bash
export LLM_PROVIDER=anthropic ANTHROPIC_API_KEY=...   # model set by ANTHROPIC_MODEL
python -m evals.run_evals --provider anthropic        # measure before trusting it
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
| Client text tries to inject instructions | Delimiter tags are stripped from client text, the system prompt marks it as data, and outputs are schema-bound. Final routing is code |
| Public API down, slow or changed shape | Timeout, one retry, then the step is traced as an error and the intake continues without that enrichment |
| CRM down or rate limiting | Adapter retries 429/5xx; the outbox retries later with backoff, then dead-letters and writes an audit entry |
| Two delivery workers at once | Each outbox row is claimed with a compare-and-set before sending (see `docs/DEBUG_LOG.md`) |
| Worker dies mid-delivery | The claim is a 5-minute lease; delivery is idempotent on the intake id |

Every run stores the provider, model and prompt version, and each step attempt stores its redacted input, output, error and latency. `GET /v1/intakes/{id}/trace` is the starting point for any investigation; `docs/RUNBOOK.md` has the procedures.

## Security and tenancy

- **Tenant isolation.** Handlers never write SQL. They use a `Repo` bound to the caller's tenant, and every query in it filters on `tenant_id`. Another tenant's id returns 404, not 403. A test scans `Repo`'s SQL for a missing tenant filter.
- **Keys.** 256-bit random API keys, stored as SHA-256 hashes, shown once, revocable. Three roles.
- **PII.** Traces, error strings and logs are redacted (email, phone, SIN-shaped and card-shaped numbers). Access logs never contain bodies or credentials. Audit entries hold ids and statuses only.
- **Audit log.** Append-only (database triggers reject UPDATE and DELETE) and hash-chained per tenant, so tampering by someone with database access is detectable.
- **Config guards.** `APP_ENV=prod` refuses to start on the mock LLM or with a non-HTTPS CRM URL.

`docs/SOC2_CONTROLS.md` maps these to SOC 2 criteria and lists what is still missing.

## Testing

```bash
python -m pytest                 # 80 tests: workflow, failure injection, security, tenancy, public APIs, CRM delivery
python -m evals.run_evals        # 13 labelled cases, 39 field checks, gated in CI
bash scripts/staging_check.sh    # boots app + mock CRM (failing its first 2 writes), runs the smoke test
```

What the two eval modes tell you:

- **Mock provider** (CI default). The mock is keyword rules, so a pass shows that the pipeline, contracts, guards and routing work end to end. It says nothing about model quality.
- **`--provider anthropic`.** Runs the same cases against the real model. This is the number that matters for prompt changes. It has not been run in this repository's history, because no API key was available when it was built; expect to tune prompts and add cases from real misses.

## Deploying the public demo

`render.yaml` is a [Render](https://render.com) Blueprint for the free plan: it builds the Dockerfile and starts the service in demo mode.

1. Open `https://render.com/deploy?repo=https://github.com/dsodol/ds_jurova_demo` and sign in with GitHub.
2. Apply the Blueprint. The service comes up at `https://<service-name>.onrender.com`.

Demo mode (`DEMO_MODE=1`) seeds one fictional firm, publishes an API key for it through `GET /v1/demo` so the console works without setup, and runs the mock CRM inside the same process, reached over HTTP through the production adapter. It refuses to start with `APP_ENV=prod`. Everyone with the link shares one workspace, and on the free plan the data resets whenever the service restarts.

Any host that runs a Docker image and sets `PORT` works the same way.

## Staging

`docker-compose.staging.yml` runs the production image against the mock CRM, with a polling outbox worker. `MOCK_CRM_FAIL_FIRST=N` rehearses a CRM outage. Without Docker, `scripts/staging_check.sh` runs the same stack as local processes; CI runs it on every pull request.

## Layout

```
app/main.py              HTTP API, auth, roles
app/workflow/runner.py   step orchestration, validation, repair, tracing
app/workflow/rules.py    conflict check, limitation flag, final decision
app/llm/                 provider interface, Anthropic client, mock, versioned prompts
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
- **The compose file has not been run.** It was written without a Docker daemon available. The process-based staging check covers the same wiring.
- **The workflow runs inside the request.** Fine for a demo; with a real model, move it to a queue and return 202.
- **SQLite, one CRM credential for all tenants, in-memory rate limiting.** Each is a single-instance simplification. Postgres with row-level security, per-tenant CRM credentials in a secrets manager, and a shared rate-limit store are the next steps.
- **Conflict matching is name similarity over the whole list.** It will miss aliases and will not scale past a few thousand parties without an index.
- **GLEIF only lists entities that hold an LEI**, which is mostly larger companies, funds and regulated firms. "Not found" means "no LEI", not "does not exist". A provincial or federal corporate registry would cover more, but those need keys.
- **The holiday calendar is Nager.Date's list of public holidays**, which is not identical to the holidays a court or statute recognises. It is a prompt to check, not a computation of the legal deadline.
- **Limitation logic covers one rule** (Ontario's basic two-year period, from the stated incident date) and ignores discoverability and exceptions.
- **No encryption at rest in the app.** Assumes disk-level encryption from the host.
